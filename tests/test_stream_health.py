"""Offline replay of repeated disconnects during one five-minute market."""
import asyncio
import json
from types import SimpleNamespace

from arbitrage_live_v2 import diagnostics
from arbitrage_live_v2.marketdata import Feed
from arbitrage_live_v2.stream_health import SignalBlocks, StreamHealth, StreamRetry
from conftest import NOW, activate, drain, snapshot


def test_backoff_requires_sustained_valid_evidence():
    policy = StreamRetry()
    waits = []
    for i in range(8):
        policy.sample(True, i * 10)
        waits.append(policy.failure())
    assert waits == [1, 2, 4, 8, 16, 30, 30, 30]
    policy.sample(True, 90)
    policy.sample(False, 91)
    policy.sample(True, 92)
    policy.sample(True, 96)
    assert policy.failure() == 30
    for i in range(8):
        policy.sample(True, 100 + 10*i)
        policy.sample(True, 101 + 10*i)
        assert policy.failure() == 1


def test_single_market_keeps_workers_and_requires_new_baselines(env, monkeypatch):
    feed = Feed(env.core, env.store)
    sample = snapshot()
    feed.clock = sample['feed']['timeSync']
    feed.now_us = lambda: NOW
    feed.stop_event = asyncio.Event()
    market = sample['market']
    monkeypatch.setattr('arbitrage_live_v2.marketdata.normalize_market', lambda *_: market)
    gets, workers, waits, subscriptions = [], set(), [], []

    async def get(url):
        gets.append(url)
        return dict(fd=dict(r='.05', e='1'), mts='.01')

    async def worker(*_):
        workers.add(asyncio.current_task())
        await asyncio.Event().wait()

    async def waiting(m, seconds):
        assert m is market and len(workers) == 2 and not any(w.done() for w in workers)
        assert not feed.snapshot()['books'] and not feed.book_cursors
        feed.books = snapshot()['books']  # REST alone cannot unlock the market.
        assert not feed.snapshot()['books'] and set(feed._sample_books()) == {'UP', 'DOWN'}
        waits.append(seconds)

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            assert not feed.snapshot()['books']

        async def send(self, raw):
            subscriptions.append(json.loads(raw)['assets_ids'])
            self.index = 0

        async def recv(self):
            await asyncio.sleep(0)
            self.index += 1
            if self.index == 1:
                assert not feed.books
                return 'PONG'
            if len(subscriptions) == 1:
                raise ConnectionError('secret test text')
            if self.index < 4:
                assert not feed.snapshot()['books']
                return json.dumps(dict(event_type='book', asset_id=str(9999 + self.index),
                                       timestamp=NOW//1000, asks=[dict(price='.4', size='30')]))
            assert set(feed.snapshot()['books']) == {'UP', 'DOWN'}
            assert not feed._sample_books()
            if len(subscriptions) == 2:
                feed.stream_retry.previous -= 1
                feed._sample_books()
                raise ConnectionError('secret test text')
            feed.stop_event.set()
            return 'PING'

    monkeypatch.setattr('websockets.asyncio.client.connect', lambda *a, **kw: Socket())
    feed.get, feed._wait_stream_retry = get, waiting
    feed._verify_books = feed._refresh_fees = worker
    asyncio.run(asyncio.wait_for(feed._polymarket(), 2))
    assert len(subscriptions) == 3 and waits == [1, 1]
    assert len(gets) == 2 and len(workers) == 2 and all(w.done() for w in workers)
    assert not feed.books and env.transport.posts == 0
    stats = feed.stream_stats()
    assert stats['disconnects'] == stats['recoveries'] == 2
    assert 'secret' not in json.dumps(stats)


def test_generation_change_while_signing_blocks_send(env):
    owner = activate(env, sizing='martin11', live=True)
    env.feed.value['feed']['bookGeneration'] = 7
    prepare = env.transport.prepare

    def reconnect(order):
        prepared = prepare(order)
        env.feed.value['feed']['bookGeneration'] = 8
        return prepared

    env.transport.prepare = reconnect
    env.engine.tick()
    drain(env.engine)
    state = env.store.read()
    order, = state['orders'].values()
    assert order['status'] == 'REJECTED' and '盘口订阅' in order['reason']
    assert env.transport.posts == 0 and state['instances'][owner]['account']['step'] == 0


def test_rolling_window_counts_outages_once_and_strips_provider_data():
    now = 0
    stats = StreamHealth(lambda: now)
    err = SimpleNamespace(rcvd=SimpleNamespace(code=1001, reason='secret'))
    stats.failed(NOW, err, 'protocol', True, 1)
    stats.check(False)
    now = 3
    stats.failed(NOW, err, 'timeout', False, 2)
    stats.sample(False)
    now = 6
    stats.sample(True)
    stats.check(True)
    view = stats.snapshot()
    assert view['averageMs'] == view['longestMs'] == 6000
    assert view['disconnects'] == view['connectFailures'] == view['recoveries'] == 1
    assert view['recent'][0]['closeCode'] == 1001 and 'secret' not in json.dumps(view)
    assert view['accepted'] == view['valid'] == 1 and view['samples'] == view['checks'] == 2
    now = 1807
    assert not stats.snapshot()['recent'] and not stats.snapshot()['samples']


def test_direction_blocks_deduplicated_until_same_instance_sends(env):
    now = 0
    env.engine.signal_blocks = blocks = SignalBlocks(lambda: now)
    owner = activate(env, live=True)
    snap = env.feed.value
    snap['books'] = {}
    env.engine.tick()
    assert env.engine.state()['streamHealth']['blockedSeconds'] == 1
    blocks.record(owner, snap['market'], NOW)
    blocks.record('other', snap['market'], NOW, sent=True)
    assert diagnostics.report(env.engine)['streamHealth'] == dict(blockedSeconds=1, unsentRounds=1)
    snap['books'] = snapshot()['books']
    env.engine.tick(now=NOW+1_000_000)
    drain(env.engine)
    assert env.transport.posts == 1 and blocks.snapshot()['unsentRounds'] == 0
    now = 1801
    assert not blocks.snapshot()['blockedSeconds']
