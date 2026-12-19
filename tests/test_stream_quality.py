import random
from decimal import Decimal as D

import httpx
import pytest

from arbitrage_live_v2.feed_recovery import PublicRecovery
from arbitrage_live_v2.marketdata import _update_level
from arbitrage_live_v2.stream_quality import StreamQuality, summarize
from conftest import NOW, snapshot
from test_book_freshness import headers, response_book
from test_book_lag import make_feed, refresh, sell


@pytest.mark.parametrize('bids', [False, True])
def test_repeated_numeric_price_delta_replay_matches_full_rebuild(bids):
    rng = random.Random(38)
    levels, model = [], {}
    for _ in range(1500):
        price = D(rng.randrange(1, 100))/100
        size = rng.randrange(0, 5)
        prior = list(levels)
        revised = _update_level(levels, dict(price=format(price, f'.{rng.randrange(2, 6)}f'), size=size), bids=bids)
        assert prior == levels
        levels = revised
        if size:
            model[price] = size
        else:
            model.pop(price, None)
        assert [(D(p), int(q)) for p, q in levels] == sorted(model.items(), reverse=bids)


def test_rolling_samples_ignore_quiet_and_standby_and_expire():
    clock = [0]
    q = StreamQuality(lambda: clock[0])
    q.delta(8_000_000)
    q.processed(1500)
    q.disconnects += 1
    q.sample(False, False, False)
    clock[0] = 1
    q.sample(True, False, True)
    clock[0] = 4
    q.sample(True, False, False)
    clock[0] = 5
    q.delta(250_000)
    q.delta(400_000)
    q.processed(30)
    q.processed(60)
    q.retries += 1
    q.sample(True, True, False)
    clock[0] = 600
    short, long = summarize(*q.freeze())
    assert short['samples'] == short['valid'] == 2 and short['standby'] == 1
    assert short['wsOnly'] == short['restAssisted'] == short['retries'] == 1
    assert short['sellDelay'] == dict(samples=1, p50Us=400_000, p95Us=400_000, maxUs=400_000)
    assert short['processing']['maxUs'] == 60 and short['missingEstimate'] == 2
    assert long['sellDelay']['p95Us'] == 8_000_000 and long['disconnects'] == 1
    assert long['samplerLate']['maxUs'] == 2_000_000
    clock[0] = 3605
    assert not any(w['samples'] for w in summarize(*q.freeze()))


def test_verified_rest_with_lagged_ws_counts_as_valid_not_as_a_disconnect():
    feed = make_feed()
    feed.books = snapshot()['books']
    feed._sample_books()
    sell(feed, 'UP', NOW-8_000_000)
    refresh(feed, 'UP', lambda req: httpx.Response(200, json=response_book('UP', source=NOW), headers=headers()))
    assert not feed._sample_books()
    w = feed.stream_stats()['windows'][0]
    assert w['valid'] == 2 and w['wsOnly'] == w['restAssisted'] == 1
    assert w['sellDelay']['maxUs'] == 8_000_000 and w['disconnects'] == 0


@pytest.mark.parametrize('interruption', ['rest', 'lag_below_six', 'duplicate', 'missed_sample', 'no_connection', None])
def test_severe_lag_fast_path_needs_continuous_independent_evidence(interruption):
    clock = [0]
    recovery = PublicRecovery(monotonic=lambda: clock[0])
    recovery.session_started()
    for i in range(13):
        clock[0] = i / 2
        source = NOW + (i*500_000 if interruption != 'duplicate' else 0)
        lag = 6_000_000 if interruption == 'lag_below_six' and i == 6 else 7_000_000
        recovery.observe_delta('UP', source, lag)
        if interruption != 'missed_sample' or i not in range(4, 9):
            recovery.sample_validity({'UP': interruption == 'rest' and i == 6})
        if i < 11:
            assert not recovery.due(['UP'], local_only_ready=True)
    assert not recovery.due([], local_only_ready=True)
    assert not recovery.due(['DOWN'], local_only_ready=True)
    assert not recovery.due(['UP'])
    result = recovery.due(['UP'], local_only_ready=interruption != 'no_connection')
    assert result == (None if interruption else 'stream_lag')
    recovery.begin('automatic', 'stream_lag', NOW, scope='book')
    assert not recovery.due(['UP'], local_only_ready=True)


def test_public_feed_queries_all_open_markets_without_touching_ledger_or_history(env):
    with env.store.transaction() as state:
        state['positions']['old'] = dict(status='OPEN', market=dict(marketId='earlier'))
        for i in range(110):
            state['positions'][str(i)] = dict(status='RESOLVED', market=dict(marketId='resolved'))
        state['positions']['new'] = dict(status='OPEN', market=dict(marketId='later'))
        state['orders']['unknown'] = dict(status='UNKNOWN', reserve='8', id='unknown')
    before = env.store.read()
    env.store.save_features(dict(generation=2))
    assert env.store.read() == dict(before, features=dict(generation=2))
    assert set(env.store.open_markets()) == {'earlier', 'later'}
    with pytest.raises(RuntimeError), env.store.write_batch():
        env.store.event('CANDLE_RECOVERY', at_us=NOW)
        raise RuntimeError('simulated rollback')
    assert not any(e['type'] == 'CANDLE_RECOVERY' for e in env.store.events())
    env.store.verify_events()
