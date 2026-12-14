"""Synthetic books with the observed source offsets, no live connections."""

import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace

import httpx
import pytest

from arbitrage_live_v2.book_metrics import BookMinute
from arbitrage_live_v2.diagnostics import report
from arbitrage_live_v2.feed_recovery import PublicRecovery, public_view
from arbitrage_live_v2.marketdata import Feed
from arbitrage_live_v2.pricing import fresh
from conftest import NOW, snapshot
from test_book_freshness import headers, response_book


def make_feed():
    feed = Feed(SimpleNamespace(error=True), None)
    feed.market = snapshot()['market']
    feed.now_us = lambda: NOW
    feed.clock = dict(status='synced', uncertaintyUs=228687, atUs=NOW)
    feed.stop_event = asyncio.Event()
    return feed


def sell(feed, side, source, received=NOW):
    token = feed.market['tokenByOutcome'][side]
    feed.book_event(dict(event_type='price_change', timestamp=source // 1000, price_changes=[
        dict(asset_id=token, side='SELL', price='.40', size='2')]), received)


def refresh(feed, side, callback):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(callback)) as feed.http:
            await feed._refresh_book(feed.market, side)
    asyncio.run(run())


@pytest.mark.parametrize('side,lead,age,rtt', [('UP', 10826000, 320551, 265000), ('DOWN', 10974000, 314551, 250000)])
def test_delayed_ws_during_get_cannot_veto_newer_complete_book(monkeypatch, side, lead, age, rtt):
    feed = make_feed()
    after = NOW + 551
    source = after - age
    delayed = source - lead
    feed.book_event(dict(response_book(side, source=delayed - 100000), event_type='book'), after-rtt)
    clock = [after-rtt]
    feed.now_us = lambda: clock[0]
    monkeypatch.setattr('arbitrage_live_v2.marketdata.time.monotonic_ns', lambda: clock[0]*1000)

    def get(request):
        sell(feed, side, delayed, after - 16000)
        clock[0] = after
        return httpx.Response(200, json=response_book(side, source=source), headers=headers(after))

    refresh(feed, side, get)
    check = feed.book_checks[side]
    assert check['status'] == 'confirmed' and check['rttUs'] == rtt
    assert check['snapshotSourceUs'] - check['streamSourceUs'] == lead
    saved = deepcopy(feed.books[side])
    sell(feed, side, source-1000, after+1000)
    assert feed.books[side] == saved
    feed._sample_books()
    view = feed.snapshot(after)
    book = view['books'][side]
    assert book['freshnessSource'] == 'clob_rest_snapshot' and fresh(book, after)
    assert not fresh(book, after + 2_000_001)
    minute = view['feed']['bookMinute'][side]
    assert minute['valid'] == minute['accepted'] == 1 and minute['rejected'] == 0
    assert minute['maxDelayUs'] == lead + age - 16000


@pytest.mark.parametrize('race', ['clock', 'client', 'tick-before', 'tick-during', 'newer', 'same', 'cache'])
def test_proof_cannot_cross_generation_tick_or_competing_version(race):
    feed = make_feed()
    feed.book_event(dict(response_book(), event_type='book'), NOW)
    tick = dict(event_type='tick_size_change', timestamp=(NOW-50000)//1000, asset_id='10001', new_tick_size='.001')
    if race == 'tick-before':
        feed.book_event(tick, NOW)
        feed.book_event(dict(response_book(source=NOW-100000), event_type='book'), NOW)

    def get(request):
        meta = headers()
        if race == 'clock':
            feed.time_basis.generation += 1
        elif race == 'client':
            feed.recovery.session_started()
        elif race == 'tick-during':
            feed.book_event(tick, NOW)
        elif race == 'cache':
            meta['CF-Cache-Status'] = 'HIT'
            sell(feed, 'UP', NOW-4000000)
        elif race in ('same', 'newer'):
            sell(feed, 'UP', NOW if race == 'newer' else NOW-100000)
        return httpx.Response(200, json=response_book(source=NOW-100000), headers=meta)

    refresh(feed, 'UP', get)
    assert 'verification' not in feed.books['UP']
    if race in ('clock', 'client'):
        assert not feed.book_checks
    else:
        reason = {'same': 'concurrent_version', 'newer': 'newer_stream', 'cache': 'cache'}.get(race, 'tick_changed')
        assert feed.minutes['UP'].snapshot()['reasons'] == {reason: 1}
        if race.startswith('tick'):
            assert feed.books['UP']['tickSize'] == '0.001'


def test_stale_deltas_trigger_only_if_side_is_unavailable_and_cooldown_allows():
    feed = make_feed()
    ticks = [0]
    feed.recovery = PublicRecovery(monotonic=lambda: ticks[0])
    feed.recovery.session_started()
    for i in range(6):
        ticks[0] = 2*i
        sell(feed, 'UP', NOW-20_000_000+i*2_000_000)
        feed._health('polymarket_book', 'connected', success=True)
        if i < 5:
            assert not feed.recovery.due(feed._sample_books())
    assert feed.recovery.due(['DOWN']) is None
    assert feed.recovery.due(feed._sample_books()) == 'stream_lag'
    for side in ('UP', 'DOWN'):
        refresh(feed, side, lambda request: httpx.Response(200, json=response_book(side), headers=headers()))
    feed.spot, feed.fee = snapshot()['feed']['spot'], snapshot()['fee']
    assert feed._recovery_evidence_ready()
    assert not feed.recovery.due(feed._sample_books())
    feed.recovery.begin('automatic', 'stream_lag', NOW)
    assert public_view(feed.recovery.snapshot())['recent'][0]['reasonCode'] == 'stream_lag'
    feed.recovery.session_started()
    assert not feed.recovery.lag
    for i in range(6):
        ticks[0] += 2
        sell(feed, 'UP', NOW-20_000_000+i*2_000_000)
    assert not feed.recovery.due(['UP'])


@pytest.mark.parametrize('interrupt', ['quiet', 'gap', 'duplicate', 'clean', 'clock', 'market'])
def test_no_rebuild_from_quiet_or_interrupted_stream(interrupt):
    feed = make_feed()
    ticks = [0]
    feed.recovery = PublicRecovery(monotonic=lambda: ticks[0])
    for i in range(6):
        ticks[0] = 2*i
        if interrupt == 'quiet':
            feed.book_event(dict(response_book(), event_type='book'), NOW)
        else:
            sell(feed, 'UP', NOW-20_000_000+(0 if interrupt == 'duplicate' else i*2_000_000))
    if interrupt == 'clean':
        sell(feed, 'UP', NOW-10000)
    elif interrupt == 'gap':
        ticks[0] += 4
    elif interrupt == 'clock':
        feed.clock['status'] = 'unsynced'
    elif interrupt == 'market':
        feed._clear_books()
    assert not feed.recovery.due(feed._sample_books())


def test_rolling_minute_and_report_filter(env):
    ticks = [0]
    minute = BookMinute(monotonic=lambda: ticks[0])
    minute.delta(11000000)
    minute.check('cache')
    minute.sample(False)
    for i in range(1, 60):
        ticks[0] = i
        minute.sample(True)
        minute.delta(1000)
        minute.check()
    row = minute.snapshot()
    assert row['samples'] == 60 and row['valid'] == row['accepted'] == 59
    assert row['maxDelayUs'] == 11000000 and row['lastDelayUs'] == 1000
    row['reasons']['SYNTHETIC_SECRET'] = 1
    row['reasonLabels'] = {'cache': 'SYNTHETIC_SECRET'}
    env.feed.value['feed']['bookMinute'] = dict(UP=row)
    result = report(env.engine)['bookTiming']['UP']['lastMinute']
    assert result['reasons'] == {'cache': 1} and 'SYNTHETIC_SECRET' not in json.dumps(result)
    ticks[0] = 60
    assert minute.snapshot()['maxDelayUs'] == 1000 and not minute.snapshot()['rejected']
    ticks[0] = 120
    assert minute.snapshot()['samples'] == 0 and 'lastDelayUs' not in minute.snapshot()


def test_monitor_rotates_when_socket_keeps_reporting_success(env):
    feed = make_feed()
    feed.store = env.store
    feed.reconnect_event = asyncio.Event()
    ticks = [0]
    feed.recovery = PublicRecovery(monotonic=lambda: ticks[0])
    feed.recovery.session_started()
    for i in range(6):
        ticks[0] = i * 2
        sell(feed, 'DOWN', NOW - (20 - i*2) * 1_000_000)
        feed._health('polymarket_book', 'connected', success=True)
    asyncio.run(asyncio.wait_for(feed._monitor_recovery(), timeout=1))
    assert feed.reconnect_event.is_set() and feed.market is None
    assert feed.recovery.active['reasonCode'] == 'stream_lag'
    assert feed.recovery.automatic_attempts == 1 and not feed.recovery.lag
    assert feed.minute_view['DOWN']['deltas'] == 6
    assert env.transport.posts == 0
