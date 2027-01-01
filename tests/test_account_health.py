"""Synthetic read failures only. No account, external network, or live transport writes."""
import json
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from polymarket.errors import RateLimitError, RequestRejectedError, TransportError

from arbitrage_live_v2 import audit_history, clock_recovery, diagnostics
from arbitrage_live_v2.account_health import AccountHealth
from arbitrage_live_v2.cli import Worker
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.transport import VenueTransport
from conftest import NOW, drain
from test_clock_recovery import start, update


SECRET = 'SENSITIVE_TEST_MARKER'


def timeout(*args, **kwargs):
    raise TransportError(SECRET) from httpx.ReadTimeout(SECRET)


def query(env):
    env.engine.enqueue('wallet')
    drain(env.engine)


def sdk(env):
    sender, reader = Mock(), Mock()
    transport = VenueTransport(environ={}, client=sender, read_client=reader, clock=lambda: NOW)
    transport.credential_status = lambda: {'fixture': True}
    transport.account_identity = lambda *args: None
    env.engine.transport = transport
    transport._new_client = Mock()
    return transport, sender, reader


def test_read_pool_rebuilt_without_sender_reset_and_success_verifies_external_orders(env):
    transport, sender, old = sdk(env)
    transport.prepared['untouched'] = True
    old.get_balance_allowance.side_effect = timeout
    new = transport._new_client.return_value
    new.get_balance_allowance.return_value = SimpleNamespace(balance='53000000', allowances={'x': '91000000'})
    new.list_open_orders.return_value.iter_items.return_value = [SimpleNamespace(id=SECRET, asset_id='x', market='y')]
    for i in range(3):
        query(env)
        assert env.store.read()['wallet']['atUs'] == 0
        assert old.close.call_count == int(i == 2)
    assert transport.connected and transport.read_client is None
    assert env.engine.account_health.snapshot()['awaitingVerification']
    assert transport.prepared['untouched'] and not sender.mock_calls
    query(env)
    transport._new_client.assert_called_once_with()
    assert transport.read_client is new and not sender.mock_calls
    wallet = env.store.read()['wallet']
    assert wallet['atUs'] == NOW and wallet['balance'] == '53' and len(wallet['externalOrders']) == 1
    assert not env.engine.live_enabled
    summary = diagnostics.report(env.engine)
    assert summary['accountHealth']['lastSuccessUs'] == NOW
    assert not summary['accountHealth']['awaitingVerification']
    assert [r['type'] for r in summary['accountTransitions']] == [
        'ACCOUNT_READ_RECOVERED', 'ACCOUNT_READER_RESET', 'ACCOUNT_READ_FAILED', 'ACCOUNT_READ_FAILED']
    assert summary['accountTransitions'][0]['consecutiveFailures'] == 3
    assert summary['accountHealth']['lastError']['failureCode'] == 'timeout'
    assert SECRET not in json.dumps(summary)
    assert new.get_balance_allowance.call_count == 1
    history = audit_history.report(env.store, dict(startUs=NOW-1, endUs=NOW+1, view='account'))
    assert history['count'] == 4 and SECRET not in json.dumps(history)
    assert '余额与授权查询' in history['slots'][0]['events'][0]['message']
    assert 'JOB_ERROR' not in {e['type'] for e in env.store.events()}


def test_cooldown_dedup_and_rearm_without_reusing_stale_reader(env):
    transport, sender, reader = sdk(env)
    now = [0]
    env.engine.account_health = AccountHealth(lambda: now[0])
    reader.get_balance_allowance.side_effect = httpx.RemoteProtocolError(SECRET)
    next_reader = transport._new_client.return_value
    next_reader.get_balance_allowance.side_effect = httpx.ProxyError(SECRET)
    for _ in range(10):
        query(env)
    assert not next_reader.close.called
    assert len(env.store.events(view='wallet')) == 5
    now[0] += 60_000_000_000
    query(env)
    next_reader.close.assert_called_once_with()
    assert env.engine.account_health.snapshot()['resetCount'] == 2
    assert not sender.mock_calls


@pytest.mark.parametrize('error,code', [
    (RequestRejectedError(SECRET, status=401), 'auth'), (RequestRejectedError(SECRET, status=403), 'auth'),
    (RateLimitError(SECRET), 'limit'), (RequestRejectedError(SECRET, status=429), 'limit'), (RequestRejectedError(SECRET, status=503), 'http'),
    (Rejected(SECRET), 'validation'), (ValueError(SECRET), 'format')])
def test_business_or_http_failures_do_not_cycle_clients(env, error, code):
    transport, sender, reader = sdk(env)
    reader.get_balance_allowance.side_effect = error
    for _ in range(4):
        query(env)
    item = env.engine.account_health.snapshot()['lastError']
    assert item['failureCode'] == code and item.get('httpStatus') == getattr(error, 'status', 429 if code == 'limit' else None)
    assert not reader.close.called and not sender.mock_calls
    assert len(env.store.events(view='wallet')) == 1
    assert SECRET not in json.dumps(env.store.events())


def test_worker_retries_initial_network_error_without_second_click(env):
    transport, _, reader = sdk(env)
    transport.connected = False
    transport.client = transport.read_client = None
    sender = Mock()
    transport._new_client.side_effect = [httpx.ConnectTimeout(SECRET), sender, reader]
    reader.get_balance_allowance.return_value = SimpleNamespace(balance='1000000', allowances={})
    done = Event()
    reader.list_open_orders.return_value.iter_items.side_effect = lambda: done.set() or []
    assert not env.engine.account_health.retry_initial_connection()
    query(env)
    assert env.engine.account_health.retry_initial_connection() and not transport.connected
    worker = Worker(env.engine, env.feed, network=False)
    try:
        worker.start()
        assert done.wait(3)
        drain(env.engine)
        assert env.engine.account_health.snapshot()['status'] == 'ok'
        assert not env.engine.live_enabled and not sender.mock_calls
    finally:
        worker.close()


def test_orders_failure_revokes_snapshot_and_stale_sample_cannot_recover(env):
    query(env)
    real_wallet = env.transport.wallet
    env.transport.open_orders = timeout
    query(env)
    health = env.engine.state()['accountHealth']
    assert health['lastSuccessUs'] == NOW and env.store.read()['wallet']['atUs'] == 0
    assert health['lastError']['stage'] == 'orders'
    assert {'balance','orders'} <= health['lastError']['timingsUs'].keys()
    env.transport.open_orders = lambda: []
    env.transport.wallet = lambda: dict(real_wallet(), atUs=NOW-16_000_000)
    query(env)
    assert env.engine.account_health.snapshot()['status'] == 'discarded'
    assert env.store.read()['wallet']['atUs'] == 0
    assert 'ACCOUNT_READ_RECOVERED' not in {e['type'] for e in env.store.events()}
    env.transport.wallet = real_wallet
    query(env)
    assert env.engine.account_health.snapshot()['consecutiveFailures'] == 0
    assert env.store.read()['wallet']['atUs'] == NOW


@pytest.mark.parametrize('pause', [True, False])
def test_repeat_adjustment_keeps_elapsed_time_requires_fresh_read_no_replay(env, monkeypatch, pause):
    ns = [0]
    monkeypatch.setattr(clock_recovery, 'time', SimpleNamespace(monotonic_ns=lambda: ns[0]))
    time, feed, key = start(env)
    engine = env.engine
    first = engine.clock_hold.since
    ns[0] += 70_000_000_000
    time.advance(1_000_000)
    feed.clock = time.clock.calibrate(time.measure(offset=feed.now_us()-time.wall+450_000))
    engine.tick()
    hold = diagnostics.report(engine)['liveControl']['clockHold']
    assert hold['sinceUs'] == first and hold['durationUs'] == 70_000_000 and hold['adjustments'] == 1
    assert hold['passed'] == 1
    update(env, time, feed, wallet=False)
    env.transport.open_orders = timeout
    query(env)
    engine.tick()
    assert engine.clock_hold.count == 2 and '外部挂单查询' in engine.clock_hold.reason
    assert next(e for e in env.store.events() if e['type']=='ENTRY_CHECK')['details']['code'] == 'account_review'
    if pause:
        engine.pause()
    env.transport.open_orders = lambda: []
    ns[0] += 7_000_000_000
    update(env, time, feed)
    engine.tick()
    drain(engine)
    assert engine.live_enabled == (not pause) and not engine.clock_hold
    resumed = [e for e in diagnostics.report(engine)['clockTransitions'] if e['type']=='LIVE_CLOCK_RESUMED']
    if pause:
        assert not resumed
    else:
        assert resumed[0]['durationUs'] == 77_000_000 and resumed[0]['sinceUs'] == first
    assert env.transport.prepares == env.transport.posts == 0
    assert env.store.read()['instances'][key]['account']['step'] == 1


def test_direct_review_and_background_wallet_do_not_overwrite_measurements(env):
    from concurrent.futures import ThreadPoolExecutor
    entered, finish = Event(), Event()
    wallet = env.transport.wallet
    def slow():
        entered.set()
        assert finish.wait(3)
        return wallet()
    env.transport.wallet = slow
    env.engine.enqueue('wallet')
    assert entered.wait(2)
    with ThreadPoolExecutor(max_workers=1) as pool:
        direct = pool.submit(env.engine.sync_wallet)
        try:
            assert env.engine.account_health.snapshot()['current']['stage'] == 'balance'
            assert not direct.done()
        finally:
            finish.set()
        assert direct.result(timeout=3)['atUs'] == NOW
    drain(env.engine)
    assert len([e for e in env.store.events() if e['type']=='WALLET_RECONCILED']) == 2
