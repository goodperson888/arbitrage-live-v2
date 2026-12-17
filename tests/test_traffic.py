import asyncio
import gzip
from datetime import datetime, timezone

import httpx
import pytest
from websockets.asyncio.server import serve
from websockets.asyncio.client import connect

from arbitrage_live_v2.traffic import Traffic
from arbitrage_live_v2.marketdata import Feed, MINUTE
from arbitrage_live_v2.pricing import fresh
from conftest import NOW, snapshot
from test_book_freshness import response_book, headers


def test_persist_rollover_and_projection(tmp_path):
    start = datetime(2026, 12, 17, 15, 58, tzinfo=timezone.utc).timestamp()
    t = 0
    def meter():
        return Traffic(tmp_path, wall=lambda: start+t, mono=lambda: t)
    m = meter()
    m.add('clock', 55)
    assert m.snapshot()['projectedDayBytes'] is None
    t = 59
    m.add('market', 6000)
    t = 60
    s = m.snapshot()
    assert s['projectedDayBytes'] == 8640000 and s['todayBytes'] == 6055
    m.save()
    saved = meter().snapshot()
    assert saved['todayBytes'] == 6055 and saved['sessionBytes'] == 0
    t = 120
    assert m.snapshot()['day'] == '2026-12-18' and m.snapshot()['todayBytes'] == 0
    assert m.snapshot()['sessionBytes'] == 6055 and m.snapshot()['bytesPerSecond'] == 0
    assert meter().snapshot()['todayBytes'] == 0
    m.path.write_bytes(b'{not valid')
    assert meter().snapshot()['partial']


def test_compressed_responses_and_account_redaction(tmp_path):
    meter = Traffic(tmp_path)
    body = b'PRIVATE_FIXTURE' * 1000
    wire = gzip.compress(body)
    def respond(request):
        return httpx.Response(200, stream=httpx.ByteStream(wire), headers={'Content-Encoding': 'gzip'})
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond),
                                     event_hooks={'response': [meter.public_response]}) as client:
            for path in ('book', 'api/v3/klines', 'api/v3/time', 'markets/123'):
                assert (await client.get('https://mock.invalid/'+path)).content == body
    asyncio.run(run())
    with httpx.Client(transport=httpx.MockTransport(respond), event_hooks={'response': [meter.sdk_response]}) as client:
        assert client.get('https://mock.invalid/data/order/PRIVATE_FIXTURE').content == body
    meter.save()
    assert 'PRIVATE_FIXTURE' not in meter.path.read_text()
    stats = meter.snapshot()
    assert stats['todayBytes'] == 5 * len(wire)
    for key in ('books', 'candles', 'clock', 'market', 'account'):
        assert stats['sources'][key]['todayBytes'] == len(wire)
        assert stats['sources'][key]['todayCount'] == 1


@pytest.mark.parametrize('compression', ['deflate', None])
def test_websocket_counts_before_decompression(compression):
    meter = Traffic()
    text = 'sample ' * 10000
    async def handler(ws):
        await ws.send(text)
    async def run():
        async with serve(handler, '127.0.0.1', 0, compression=compression) as server:
            port = server.sockets[0].getsockname()[1]
            async with connect(f'ws://127.0.0.1:{port}', proxy=None,
                               create_connection=meter.connection('polymarket')) as ws:
                meter.book_connected(ws)
                assert await ws.recv() == text
    asyncio.run(run())
    result = meter.snapshot()
    assert result['bookCompression'] is bool(compression)
    size = result['sources']['polymarket']['todayBytes']
    assert 0 < size < len(text)//10 if compression else size >= len(text)


@pytest.mark.parametrize('delay', [0, 7, 64, 550])
def test_resume_preserves_features_and_opens(env, delay):
    feed = Feed(env.core, env.store)
    calls = []
    now = NOW
    feed.now_us = lambda: now
    def rows(params, limit):
        tf = {'1m':1, '5m':5, '15m':15, '1h':60}[params['interval']]
        width = tf * MINUTE
        return [[(now//width-i)*width//1000, '10', '13', '9', str(10+(now//width-i)%4)]
                for i in reversed(range(limit))]
    async def get(url, params):
        calls.append(params['limit'])
        return rows(params, params['limit'])
    feed.get = get
    asyncio.run(feed._bootstrap())
    assert calls == [500]*4
    reference = Feed(env.core, env.store)
    reference.now_us = lambda: now
    # Force the old 500-row download for every timeframe even with a checkpoint.
    calls.clear()
    now += delay * MINUTE
    feed._reset_public_evidence()
    asyncio.run(feed._bootstrap())
    for interval, tf in [('1m',1),('5m',5),('15m',15),('1h',60)]:
        for start, o, h, low, c in rows(dict(interval=interval), 500):
            bar = dict(openUs=start*1000, endUs=start*1000+tf*MINUTE, open=float(o),
                       high=float(h), low=float(low), close=float(c))
            if bar['endUs'] <= now:
                reference.features.push(tf, bar, now)
            if tf == 1:
                reference.opens[str(bar['openUs'])] = dict(price=float(o), receivedUs=now)
    assert feed.features.snapshot() == reference.features.snapshot()
    assert feed.opens == dict(list(reference.opens.items())[-20:])
    if delay == 0:
        assert calls == [20]
    if delay == 550:
        assert calls[0] == 500


def test_periodic_book_avoids_same_second_only(env):
    now = NOW
    feed = Feed(env.core, env.store)
    feed.now_us = lambda: now
    feed.market = market = snapshot()['market']
    feed.clock = dict(status='synced', uncertaintyUs=100000, atUs=NOW)
    feed.stop_event = asyncio.Event()
    requests = []
    async def get(request):
        requests.append(now)
        return httpx.Response(200, json=response_book(), headers=headers(now))
    async def run():
        nonlocal now
        async with httpx.AsyncClient(transport=httpx.MockTransport(get)) as feed.http:
            for i in range(10):
                now = NOW+i*500000
                await feed._refresh_book(market, 'UP', periodic=True)
                assert fresh(feed.snapshot(now)['books']['UP'], now)
            assert requests == [NOW+i*1000000 for i in range(5)]
            assert not fresh(feed.snapshot(now)['books']['UP'], NOW+6000001)
            feed.book_checks['UP']['status'] = 'blocked'
            await feed._refresh_book(market, 'UP', periodic=True)
            assert len(requests) == 6
    asyncio.run(run())
