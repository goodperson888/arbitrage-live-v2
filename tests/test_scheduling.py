"""Synthetic time, local stores and mock endpoints only."""
import asyncio
from concurrent.futures import Future

import httpx
import pytest

from arbitrage_live_v2.cli import decision_wait, wallet_sync_due
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.diagnostics import report
from arbitrage_live_v2.marketdata import Feed
from arbitrage_live_v2.network import NetworkSettings, profile
from arbitrage_live_v2.pricing import fresh
from conftest import NOW, activate, drain, snapshot
from test_application_clock import Time
from test_book_freshness import headers, response_book


def test_quiet_asks_renew_before_expiry_rounding_http_date_down(env):
    feed = Feed(env.core, env.store)
    feed.stop_event = asyncio.Event()
    feed.market = market = snapshot()['market']
    feed.clock = dict(status='synced', uncertaintyUs=100_000, atUs=NOW)
    now = NOW + 850_000
    feed.now_us = lambda: now
    calls = []

    def reply(request):
        calls.append(now)
        return httpx.Response(200, json=response_book(), headers=headers(now))

    async def run():
        nonlocal now
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as feed.http:
            for i in range(100):
                now = NOW + 850_000 + i * 100_000
                await feed._refresh_book(market, 'UP', periodic=True)
                assert fresh(feed.snapshot(now)['books']['UP'], now)
            assert len(calls) == 11
            assert not fresh(feed.snapshot(now)['books']['UP'], now + 2_000_001)

    asyncio.run(run())


def test_slow_down_does_not_hold_up_renewals_or_duplicate_requests(env):
    feed = Feed(env.core, env.store)
    feed.stop_event = asyncio.Event()
    feed.clock['status'] = 'synced'
    feed.market = market = snapshot()['market']
    feed.now_us = lambda: NOW
    requests = []

    async def run():
        ready = asyncio.Event()

        async def refresh(_, side, **kwargs):
            requests.append(side)
            if side == 'DOWN':
                await ready.wait()
            elif requests.count('UP') == 2:
                feed.stop_event.set()
                ready.set()

        feed._refresh_book = refresh
        await asyncio.wait_for(feed._verify_books(market), 1)
        assert requests.count('UP') == 2 and requests.count('DOWN') == 1
    asyncio.run(run())


def test_isolated_clock_backoff_and_fast_second_success(env, monkeypatch):
    time = Time(0)
    feed = Feed(env.core, env.store, time_basis=time.clock)
    feed.scheduling = env.engine.scheduling
    delays = []

    async def wait(seconds):
        delays.append(seconds)
        time.advance(round(seconds * 1e6))

    def get(request):
        if len(delays) < 5:
            raise httpx.ConnectTimeout('mock')
        value = {'serverTime': time.wall // 1000} if 'binance' in request.url.host else time.wall // 1000000
        return httpx.Response(200, json=value)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(get)) as feed.clock_http:
            for n in range(7):
                await feed._clock()
                assert (feed.clock['status'] == 'synced') == (n >= 5)
            assert delays == [1, 2, 4, 8, 15, 1.5, 15]
            assert feed._fee_after_us == feed.clock['history'][-2]['atUs']
            assert report(env.engine)['streamHealth']['scheduling']['clockRequest']['samples'] == 7

    monkeypatch.setattr(asyncio, 'sleep', wait)
    asyncio.run(run())


def test_maintenance_skips_history_but_keeps_all_unresolved_and_live_refresh(env):
    owner = activate(env)
    with env.store.transaction() as s:
        s['wallet']['atUs'] = NOW
        s['orders']['unknown'] = dict(status='UNKNOWN', id='unknown', createdUs=NOW)
        for i in range(110):
            s['orders'][str(i)] = dict(status='REJECTED', id=str(i), createdUs=NOW+i)
    data = env.store.maintenance_state(include_orders=True)
    assert list(data['instances']) == [owner]
    assert data['orders'] == {'unknown': dict(id='unknown', status='UNKNOWN')}
    assert not wallet_sync_due(data, NOW+5_000_000)
    assert wallet_sync_due(data, NOW+5_000_000, live=True)
    assert wallet_sync_due(data, NOW+200_000, after=NOW+1)
    assert decision_wait(NOW+975_000) == .025
    assert env.engine.tick(now=NOW) and not env.engine.tick(now=NOW+975_000)


def test_proxy_switch_waits_for_drain_preserves_unknown_and_rechecks_wallet(env, monkeypatch):
    engine = env.engine
    key = activate(env, sizing='martin11')
    with env.store.transaction() as state:
        state['instances'][key]['account'].update(step=3, cyclePnl='-7')
        state['orders']['pending'] = dict(id='pending', instanceId=key, status='UNKNOWN', reserve='8', createdUs=NOW)
    settings = engine.network_settings = NetworkSettings(env.store, profile(), 'default', True)
    env.feed.running = True
    calls = []
    monkeypatch.setattr(type(env.transport), 'switch_proxy', lambda self, url: calls.append(('sdk', url)), raising=False)
    env.feed.request_reconnect = lambda profile: calls.append(('public', profile['proxyUrl']))
    env.transport.wallet = lambda: calls.append(('read', None)) or dict(atUs=NOW, balance='100', allowance='100')
    engine.live_enabled = True
    old = engine.jobs['wallet:wallet'] = Future()
    target = profile(proxy_url='http://127.0.0.1:8899')
    pending = engine.save_network(target)
    assert pending['applying'] and not engine.live_enabled and not calls
    assert settings.restart_required and pending['active'] != target
    old.set_result(None)
    assert engine.apply_pending_network()
    drain(engine)
    assert calls == [('sdk', target['proxyUrl']), ('public', target['proxyUrl']), ('read', None)]
    assert settings.active == target and not settings.restart_required and not settings.pending
    s = env.store.read()
    assert s['instances'][key]['account']['step'] == 3 and s['orders']['pending']['reserve'] == '8'
    assert s['orders']['pending']['status'] == 'UNKNOWN' and not engine.live_enabled
    assert not env.transport.posts and s['wallet']['atUs'] == NOW
    env.store.verify_events()


def test_partial_proxy_switch_cannot_be_cleared_by_resaving_old_profile(env, monkeypatch):
    settings = env.engine.network_settings = NetworkSettings(env.store, profile(), 'default', True)
    env.feed.running = True
    monkeypatch.setattr(type(env.transport), 'switch_proxy', lambda self, url: None, raising=False)
    def stopped(**kwargs):
        raise RuntimeError('mock')
    env.feed.request_reconnect = stopped
    for target in (profile('direct'), profile()):
        with pytest.raises(Rejected, match='连接重建失败'):
            env.engine.save_network(target)
        assert settings.restart_required and not env.engine.live_enabled
        assert env.store.read()['wallet']['atUs'] == 0


def test_decision_captures_receipts_arriving_during_diagnostics(env, monkeypatch):
    feed = Feed(env.core, env.store)
    t = [NOW]
    env.engine.clock = lambda: t[0]
    env.engine.feed = feed
    captured = []

    def arriving(*args):
        t[0] += 5_000
        feed.books = snapshot(now=t[0])['books']

    monkeypatch.setattr(env.engine.execution_diagnostics, 'snapshot', arriving)
    monkeypatch.setattr(env.engine, '_tick', lambda snap, now: captured.append((now, fresh(snap['books']['UP'], now))))
    assert env.engine.tick() and not env.engine.tick()
    assert captured == [(NOW + 5_000, True)]
    assert decision_wait(NOW + 1_005_000, NOW // 1_000_000) == 0


@pytest.mark.parametrize('limited', [True, False])
def test_armed_retry_transient_timeout_but_back_off_rate_limit(env, limited):
    feed = Feed(env.core, env.store)
    feed.live_monitoring = True
    feed.stop_event = asyncio.Event()
    feed.market = market = snapshot()['market']
    feed.now_us = lambda: NOW
    feed.book_checks['UP'] = dict(retryCount=5)

    def reply(_):
        if limited:
            return httpx.Response(429)
        raise httpx.ReadTimeout('mock timeout')

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as feed.http:
            await feed._refresh_book(market, 'UP', periodic=True)
        assert feed.book_checks['UP']['nextRetryUs'] == NOW + (4_000_000 if limited else 500_000)
        assert not feed.books
    asyncio.run(run())
