"""Synthetic outage; no external connections, credentials or trading endpoints."""

import asyncio
from copy import deepcopy

import httpx
import pytest

from arbitrage_live_v2.common import canonical
from arbitrage_live_v2.diagnostics import report
from arbitrage_live_v2.marketdata import Feed
from conftest import START, bundle, drain, snapshot, spec_for
from test_application_clock import Time, calibrated_feed
from test_clock_recovery import update


def test_first_good_clock_releases_network_sleepers_only(env, monkeypatch):
    tm = Time(0)
    feed = Feed(env.core, env.store, time_basis=tm.clock)
    feed.clock = tm.clock.calibrate(tm.measure(offset=0))
    feed.market = snapshot()["market"]
    online = False

    def reply(request):
        if not online:
            raise httpx.ConnectTimeout("offline")
        value = {"serverTime": tm.wall // 1000} if "binance" in request.url.host else tm.wall // 1000000
        return httpx.Response(200, json=value)

    async def skip_clock_delay(seconds):
        tm.advance(round(seconds * 1e6))

    async def run():
        nonlocal online
        feed.stop_event = asyncio.Event()
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as feed.clock_http:
            monkeypatch.setattr(asyncio, "sleep", skip_clock_delay)
            await feed._clock()
            assert feed.clock["status"] != "synced"
            feed._health("polymarket_book", "reconnecting", failure={"failureCode": "timeout"})
            book = asyncio.create_task(feed._wait_stream_retry(feed.market, 30))
            started, retried = asyncio.Event(), asyncio.Event()
            calls = []

            async def fail_once():
                calls.append(1)
                if len(calls) == 1:
                    started.set()
                    raise ConnectionError("offline")
                retried.set()
                await feed.stop_event.wait()

            task = asyncio.create_task(feed._retry("binance", fail_once))
            await started.wait()
            feed._health(
                "polymarket_book", "reconnecting", failure={"failureCode": "http", "httpStatus": 429}
            )
            limited = asyncio.create_task(feed._wait_stream_retry(feed.market, 30))
            await feed._clock()
            assert not book.done() and not retried.is_set()
            online = True
            await feed._clock()
            assert feed.clock["status"] == "synced"
            await asyncio.wait_for(asyncio.gather(book, retried.wait()), 0.9)
            assert not limited.done() and len(calls) == 2
            # New failures may not reuse that pulse; routine 15s samples cannot skip backoff.
            feed._health("polymarket_book", "reconnecting", failure={"failureCode": "timeout"})
            later = asyncio.create_task(feed._wait_stream_retry(feed.market, 30))
            await feed._clock()
            done, _ = await asyncio.wait({later, limited}, timeout=0.6)
            assert not done
            feed.stop_event.set()
            await asyncio.wait_for(asyncio.gather(later, limited, task), 0.5)

    asyncio.run(run())
    assert not env.engine.live_enabled and env.transport.posts == 0


@pytest.mark.parametrize("pause", [True, False])
def test_cross_market_recovery_preserves_original_authority_and_step(env, pause):
    tm = Time()
    feed = calibrated_feed(env, tm)
    engine = env.engine
    value = bundle(env.core, spec_for(mode="A5", id="T073_A5_NONE", gapReset=False), sizing="martin11")
    engine.import_bundle(canonical(value))
    iid = engine.activate(value["contentHash"])
    engine.configure(dict(baseAmount="2"))
    engine.sync_wallet()
    engine.enable("开启真实交易")
    with env.store.transaction() as state:
        state["instances"][iid]["account"].update(step=1, cyclePnl="-2", cycleTrades=1)
    feed._reset_public_evidence()
    tm.advance(3_000_000)
    engine.tick()
    assert engine.clock_hold and not engine.clock_hold.count
    if pause:
        engine.pause()
    tm.advance(597_000_000)
    engine.tick()
    assert env.transport.posts == 0
    start = START + 600_000_000
    for n in range(4):
        update(env, tm, feed, wallet=n >= 2)
        fresh = snapshot(now=feed.now_us())
        feed.features.snapshot = lambda: deepcopy(fresh["data"])
        feed.market = dict(
            fresh["market"],
            startUs=start,
            endUs=start + 300_000_000,
            slug=f"btc-updown-5m-{start // 1000000}",
            marketId="next",
        )
        feed.opens = {str(start): dict(price=100.0, receivedUs=start)}
        if n < 3:
            for book in feed.books.values():
                book["asks"] = []
        engine.tick()
        drain(engine)
        if n == 1 and not pause:
            assert engine.clock_hold.stage == "wallet" and engine.clock_hold.count == 2
        if n < 3:
            assert env.transport.posts == 0
    account = env.store.read()["instances"][iid]["account"]
    assert (account["step"], account["cyclePnl"]) == (1, "-2")
    ctl = report(engine)["liveControl"]
    assert not ctl["clockHold"] and ctl["enabled"] is not pause
    if pause:
        assert ctl["current"]["code"] == "user_pause" and not ctl["lastResume"]
        assert env.transport.posts == 0
    else:
        assert ctl["lastResume"]["currentSession"] and ctl["lastResume"]["samples"] == 2
        assert env.transport.posts == 1
        assert next(iter(env.store.read()["orders"].values()))["nominalAmount"] == "4"
        engine.pause()
        with env.store.transaction():
            env.store.event("PROCESS_STARTED", mode="observe")
        assert not report(engine)["liveControl"]["lastResume"]["currentSession"]
