"""Offline continuity tests for the V2 host, never a second strategy implementation."""
import asyncio
import json
from copy import deepcopy

import pytest
from arbitrage_live_v2 import audit_history
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.marketdata import Feed, Features, MINUTE
from conftest import START, NOW, activate, drain


def bar(end):
    return dict(openUs=end-MINUTE, endUs=end, open=101., close=102., low=99., high=105.+(end//MINUTE)%13)


def row(end):
    b = bar(end)
    return [b['openUs']//1000, b['open'], b['high'], b['low'], b['close'], 0, end//1000-1]


def seed(env, until):
    feed = Feed(env.core, env.store)
    for i in reversed(range(125)):
        t = until-i*MINUTE
        feed.features.minute(bar(t), t+5000)
    return feed


def test_repair_across_all_timeframes_is_same_as_unbroken_history_and_restart(env):
    start = START-2*MINUTE
    feed = seed(env, start)
    target = START+MINUTE
    now = target+1_500_000
    feed.now_us = lambda: now
    oracle = deepcopy(feed.features)
    ends = range(start+MINUTE, target+1, MINUTE)
    for end in ends:
        oracle.minute(bar(end), now)

    async def get(url, params):
        assert params == dict(symbol='BTCUSDT', interval='1m', startTime=start//1000,
                              endTime=target//1000-1, limit=3)
        assert feed.snapshot()['feed']['candles']['blocked'] and not feed.snapshot()['data']['rows']
        return [row(t) for t in ends]
    feed.get = get
    with pytest.raises(Rejected):
        feed.features.minute(bar(target), now)
    asyncio.run(feed._catch_up(feed.time_basis.generation, target))
    assert feed.features.checkpoint() == oracle.checkpoint() == Feed(env.core, env.store).features.checkpoint()
    assert not feed.features.minute(bar(target), now+1)
    assert not feed.snapshot()['feed']['candles']['blocked']
    assert all(t.s['atr'] for (tf, _, _), t in feed.features.state.trends.items() if tf == 1)
    result = audit_history.report(env.store, dict(startUs=now-1, endUs=now+1, view='feed'))
    trace = [e['candles'] for e in result['slots'][0]['events'] if e['type']=='CANDLE_RECOVERY']
    assert {e['status'] for e in trace} == {'repairing','repaired'}
    assert max(e['filled'] for e in trace) == 3 and trace[0]['firstMissingEndUs'] == start+MINUTE


@pytest.mark.parametrize('bad', ['empty','duplicate','hole','future','ohlc','reversed','close','timeout'])
def test_invalid_repair_never_publishes_partial_prefix_then_recovers(env, bad):
    feed = seed(env, START)
    feed.now_us = lambda: NOW
    previous = feed.features.checkpoint()
    target = START + 2*MINUTE
    rows = [row(START+MINUTE), row(target)]
    async def get(*args):
        if bad == 'timeout':
            raise TimeoutError('not exported')
        if bad == 'ohlc':
            return [rows[0], [rows[1][0], 101, 100, 99, 102]]
        if bad == 'close':
            return [rows[0], rows[1][:-1]+[0]]
        return dict(empty=[], duplicate=rows[:1]*2, hole=rows[1:], reversed=rows[::-1],
                    future=rows+[row(target+MINUTE)]).get(bad, rows)
    feed.get = get
    with pytest.raises((Rejected, TimeoutError)):
        asyncio.run(feed._catch_up(feed.time_basis.generation, target))
    assert feed.features.checkpoint() == previous
    assert feed.snapshot()['feed']['candles']['blocked'] and not feed.snapshot()['data']['rows']
    bad = None
    asyncio.run(feed._catch_up(feed.time_basis.generation, target))
    assert feed.candle_repair['attempts'] == 2 and feed.candle_repair['filled'] == 2
    assert feed.features.state.last_end[1] == target


def test_discard_old_clock_reply(env):
    feed = seed(env, START)
    feed.now_us = lambda: NOW
    async def get(*args):
        feed.features = Features(env.core)
        return [row(START+MINUTE)]
    feed.get = get
    asyncio.run(feed._catch_up(feed.time_basis.generation, START+MINUTE))
    assert not feed.features.state.last_end[1] and not feed.opens


@pytest.mark.parametrize('mode', ['connected', 'late_close', 'trade_only', 'on_time'])
def test_ws_gap_and_seed_subscription_race(env, monkeypatch, mode):
    feed = seed(env, START)
    feed.stop_event = asyncio.Event()
    end = START + MINUTE
    now = [end+1 if mode == 'connected' else end-500_000]
    feed.now_us = lambda: now[0]
    calls = []
    async def bootstrap():
        pass
    async def get(url, params):
        calls.append(params)
        return [row(end)]
    class Socket:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *exc):
            pass
        async def recv(self):
            feed.stop_event.set()
            if mode == 'trade_only':
                now[0] = end + 2_500_000
                return json.dumps(dict(data=dict(e='trade', T=now[0]//1000, p='104')))
            t = end+MINUTE if mode == 'late_close' else end
            now[0] = t+50_000
            b = bar(t)
            return json.dumps(dict(data=dict(e='kline', k=dict(t=b['openUs']//1000, T=t//1000-1,
                x=True, o=b['open'], h=b['high'], l=b['low'], c=b['close'], v='1.23', q='456'))))
    monkeypatch.setattr('websockets.asyncio.client.connect', lambda *a, **k: Socket())
    feed._bootstrap, feed.get = bootstrap, get
    asyncio.run(feed._binance())
    assert len(calls) == int(mode!='on_time')
    assert feed.features.state.last_end[1] == (end+MINUTE if mode=='late_close' else end)
    assert feed.features.state.rows['1:14:2'][-1]['atr']
    if mode == 'on_time':
        assert feed.features.volume_minutes[str(START)]['volume'] == 1.23
    assert not env.transport.posts


def test_gap_does_not_consume_first_opportunity_or_advance_cycle(env):
    owner = activate(env, sizing='martin11', live=True)
    env.feed.value['feed']['candles'] = dict(blocked=True)
    env.engine.tick()
    drain(env.engine)
    state = env.store.read()
    assert not state['probes'] and not state['orders'] and not env.transport.posts
    assert state['instances'][owner]['account']['step'] == 0
    assert '分钟线' in state['instances'][owner]['reason']


def test_seed_uses_one_request_cutoff_then_catches_up_at_subscribe(env):
    feed = Feed(env.core, env.store)
    now = [START + MINUTE - 10_000]
    feed.now_us = lambda: now[0]
    calls = []
    async def get(url, params):
        calls.append(params)
        now[0] = START + MINUTE + 200_000
        if 'startTime' in params:
            return [row(START+MINUTE)]
        step = {'1m':1, '5m':5, '15m':15, '1h':60}[params['interval']]*MINUTE
        return [[(START-i*step)//1000,101,110,99,101] for i in reversed(range(500))]
    feed.get = get
    asyncio.run(feed._bootstrap())
    assert feed.features.state.last_end[1] == START  # response arrived after close; last row was provisional
    asyncio.run(feed._catch_up(0, START+MINUTE))
    assert feed.features.state.rows['1:14:2'][-1]['close'] == 102 and len(calls) == 5
    assert feed.features.state.rows['1:14:2'][-1]['receivedUs'] == now[0]


def test_seed_missing_internal_row_never_replaces_any_timeframe(env):
    feed = seed(env, START)
    feed.now_us = lambda: START + 6*MINUTE
    previous = feed.features.checkpoint()
    async def get(url, params):
        if params['interval'] == '1m':
            return [row(START+i*MINUTE) for i in range(-13,7)]
        return [[(START-i*5*MINUTE)//1000,101,110,99,101] for i in (3,1,0)]
    feed.get = get
    with pytest.raises(Rejected):
        asyncio.run(feed._bootstrap())
    assert feed.features.checkpoint() == previous and feed.snapshot()['feed']['candles']['blocked']
