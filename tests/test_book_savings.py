"""Local-only checks covering the standby boundary, socket lifetime and live controls."""
import asyncio
from copy import deepcopy
from decimal import Decimal
import json
from types import SimpleNamespace

import pytest
from arbitrage_live_v2.book_savings import standby_reason
from arbitrage_live_v2.common import canonical, Rejected
from arbitrage_live_v2.marketdata import Feed
from conftest import NOW, START, bundle, drain, fill, snapshot, spec_for


def start(env):
    value = bundle(env.core, spec_for('A5', gapReset=False, lagMs=0), sizing='martin11')
    env.engine.import_bundle(canonical(value))
    key = env.engine.activate(value['contentHash'])
    env.engine.configure(dict(baseAmount='2'))
    env.engine.sync_wallet()
    env.engine.enable('开启真实交易')
    return key


def test_window_boundary_and_no_break_if_entry_or_retry_possible(env):
    instance = start(env)
    s = env.store.read()
    def reason(left, live=True):
        now = START + 300_000_000 - left
        return standby_reason(s, snapshot(now=now), now, live=live)
    for seconds in (296, 270, 178, 30, 29, 28, 0):
        assert reason(seconds * 1_000_000) is None
    assert reason(27_000_000) == 'window_closed'
    assert reason(27_000_000, False) is None
    inst = s['instances'][instance]
    inst['executionRetry'] = {'attempt': 2}
    assert reason(27_000_000) is None
    del inst['executionRetry']
    inst['account']['pending'] = {'orderId': 'waiting'}
    assert reason(27_000_000) is None
    inst['account']['pending'] = None
    s['bundles'][inst['contentHash']]['strategy']['definition']['gapReset'] = True
    assert reason(27_000_000) is None


def test_only_confirmed_current_position_can_suspend_stream(env):
    instance = start(env)
    leases = []
    env.feed.allow_book_standby = lambda market, reason: leases.append((market, reason))
    env.engine.tick()
    assert leases[-1][1] is None
    drain(env.engine)
    key, = env.store.read()['orders']
    def reason(s):
        return standby_reason(s, env.feed.value, NOW, live=True)
    assert reason(env.store.read()) is None
    shares = env.store.read()['orders'][key]['execution']['shares']
    env.engine.apply_report(key, dict(terminal=False, originalQuantity=shares, fills=[fill(quantity='2')]))
    assert reason(env.store.read()) is None
    env.engine.apply_report(key, dict(terminal=True, originalQuantity=shares,
                                      fills=[fill('t2', quantity=str(Decimal(shares) - 2))]))
    s = env.store.read()
    assert reason(s) == 'filled'
    before = deepcopy(s['instances'][instance])
    for delta in [dict(status='UNKNOWN'),dict(status='PARTIAL_FILLED'),dict(manualTest=True),dict(integrityIssue=True)]:
        changed = deepcopy(s)
        changed['orders'][key].update(delta)
        assert reason(changed) is None
    s['positions'][key]['market']['marketId'] = 'another'
    assert reason(s) is None
    env.engine.set_book_savings(False)
    assert reason(env.store.read()) is None
    assert env.engine.live_enabled and env.store.read()['instances'][instance] == before
    assert env.engine.state()['bookSavings'] is False
    with pytest.raises(Rejected):
        env.engine.set_book_savings('true')
    env.engine.set_book_savings(True)
    assert reason(env.store.read()) == 'filled'
    env.engine.tick(snapshot(now=NOW+1_000_000), NOW+1_000_000)
    assert leases[-1] == (env.feed.value['market'], 'filled')
    env.feed.value['health']['polymarket_book'] = dict(status='standby', phase='filled')
    assert 'standby' in [item['id'] for item in env.engine.state()['readiness']['entryBlockers']]
    env.engine.pause()
    assert leases[-1] == (None, None)
    assert env.transport.posts == 1


@pytest.mark.parametrize('wake', ['rollover', 'disable', 'lease'])
def test_standby_keeps_workers_and_resubscribes_with_clean_books(env, monkeypatch, wake):
    feed = Feed(env.core, env.store)
    feed.stop_event = asyncio.Event()
    now = NOW
    feed.now_us = lambda: now
    market = snapshot()['market']
    next_market = dict(market, marketId='next', startUs=market['endUs'], endUs=market['endUs']+300_000_000,
                       tokenByOutcome={'UP':'3','DOWN':'4'})
    monkeypatch.setattr('arbitrage_live_v2.marketdata.normalize_market', lambda *_: market if now == NOW else next_market)
    async def get(url):
        return dict(fd=dict(r='.05', e='1'), mts='.01')
    feed.get = get
    active = set()
    async def worker(*args):
        task = asyncio.current_task()
        active.add(task)
        try:
            await asyncio.Event().wait()
        finally:
            active.discard(task)
    feed._verify_books = feed._refresh_fees = worker
    sent = []
    class Socket:
        protocol = SimpleNamespace(extensions=[SimpleNamespace(name='permessage-deflate')])
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_):
            pass
        async def send(self, raw):
            sent.append(json.loads(raw)['assets_ids'])
        async def recv(self):
            await asyncio.sleep(0)
            if len(sent) == 1:
                feed.books = snapshot()['books']
                feed.allow_book_standby(market, 'filled')
            else:
                assert not feed.books
                assert feed._standby_reason(feed.market) is None
                feed.stop_event.set()
            return 'PONG'
        async def close(self):
            assert len(active) == 2
    monkeypatch.setattr('websockets.asyncio.client.connect', lambda *a, **k: Socket())
    async def run():
        nonlocal now
        task = asyncio.create_task(feed._polymarket())
        while not feed.traffic.snapshot()['standbyReason']:
            if task.done():
                await task
                pytest.fail('did not enter standby')
            await asyncio.sleep(.01)
        assert len(active) == 2 and feed.health['polymarket_book']['status'] == 'standby'
        if wake == 'disable':
            feed.allow_book_standby(None, None)
        elif wake == 'lease':
            feed._standby = (market, 'filled', 0)
        else:
            now = market['endUs']
        await task
        assert not active and not feed.traffic.snapshot()['standbyReason']
        assert not feed.books and feed.health['polymarket_book']['status'] == 'connecting'
        assert 'lastMessageUs' not in feed.health['polymarket_book']
        assert feed.traffic.snapshot()['bookCompression'] is True
        await feed._polymarket()
        assert sent == [['10001','10002'], ['3','4'] if wake == 'rollover' else ['10001','10002']]
    asyncio.run(asyncio.wait_for(run(), timeout=3))
