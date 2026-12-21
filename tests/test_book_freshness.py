import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from email.utils import format_datetime
import json

import httpx
import pytest

from arbitrage_live_v2.book_freshness import decision_book, snapshot_proof
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.marketdata import Feed
from arbitrage_live_v2.pricing import fresh
from conftest import NOW, activate, drain, snapshot


def response_book(side="UP", *, source=NOW - 5_000_000):
    market = snapshot()["market"]
    return dict(market=market["conditionId"], asset_id=market["tokenByOutcome"][side],
                timestamp=str(source // 1000), hash="a" * 40,
                asks=[dict(price=".40", size="10000")], bids=[dict(price=".39", size="10000")],
                min_order_size="1", tick_size=".01")


def headers(at=NOW):
    return httpx.Headers({"Date": format_datetime(datetime.fromtimestamp(at / 1e6, timezone.utc), usegmt=True),
                          "CF-Cache-Status": "DYNAMIC"})


def proof(raw=None, *, source_date=NOW, **overrides):
    raw = raw or response_book()
    options = dict(market=snapshot()["market"], token="10001", before_us=NOW - 100_000,
                   after_us=NOW, elapsed_us=100_000, clock=dict(status="synced", uncertaintyUs=100_000))
    options.update(overrides)
    return snapshot_proof(raw, headers(source_date), **options)


def verified(side="UP"):
    raw = response_book(side)
    book = dict(snapshot()["books"][side], sourceUs=NOW - 5_000_000, receivedUs=NOW,
                tokenId=raw["asset_id"], verification=proof(raw, token=raw["asset_id"]))
    return decision_book(book)


def test_quiet_book_keeps_raw_time_but_new_full_response_is_fresh_to_same_core(env):
    book = verified()
    assert book["rawSourceUs"] == NOW - 5_000_000
    assert book["sourceUs"] == NOW
    assert not fresh(dict(book, sourceUs=book["rawSourceUs"]), NOW)
    assert fresh(book, NOW) and env.core.runtime.book_allowed(__import__('conftest').spec_for(), book, NOW)
    assert not fresh(book, NOW + 2_000_001)
    assert book["verification"]["bookHash"] == "a" * 40


@pytest.mark.parametrize("mutation", ["market", "token", "asks", "bids", "hash", "future", "duplicate", "minimum", "tick"])
def test_full_response_identity_and_shape_are_required(mutation):
    raw = response_book()
    if mutation == "market":
        raw["market"] = "wrong-market"
    elif mutation == "token":
        raw["asset_id"] = "other-token"
    elif mutation in {"asks", "bids"}:
        raw.pop(mutation)
    elif mutation == "hash":
        raw["hash"] = "not-a-version-hash"
    elif mutation == "future":
        raw["timestamp"] = str((NOW + 2_000_000) // 1000)
    elif mutation == "duplicate":
        raw["asks"].append(dict(price="0.400", size="1"))
    elif mutation == "minimum":
        raw["min_order_size"] = "0"
    elif mutation == "tick":
        raw["tick_size"] = "0"
    with pytest.raises(Rejected):
        proof(raw)


@pytest.mark.parametrize("case", ["old-date", "future-date", "no-date", "cache-hit", "age", "invalid-age", "slow", "clock-jump", "unsynced"])
def test_old_cached_slow_or_unclocked_confirmation_cannot_refresh_book(case):
    raw, meta = response_book(), headers()
    options = dict(market=snapshot()["market"], token="10001", before_us=NOW-100_000,
                   after_us=NOW, elapsed_us=100_000, clock=dict(status="synced", uncertaintyUs=100_000))
    if case == "old-date":
        meta = headers(NOW - 5_000_000)
    elif case == "future-date":
        meta = headers(NOW + 5_000_000)
    elif case == "no-date":
        meta = httpx.Headers()
    elif case == "cache-hit":
        meta["CF-Cache-Status"] = "HIT"
    elif case == "age":
        meta["Age"] = "1"
    elif case == "invalid-age":
        meta["Age"] = "not-a-number"
    elif case == "slow":
        options.update(before_us=NOW - 2_000_000, elapsed_us=2_000_000)
    elif case == "clock-jump":
        options["elapsed_us"] = 1
    elif case == "unsynced":
        options["clock"]["status"] = "unsynced"
    with pytest.raises(Rejected):
        snapshot_proof(raw, meta, **options)


def test_confirmation_is_bound_to_exact_depth_token_and_order_metadata():
    book = verified()
    raw = dict(book, sourceUs=book["rawSourceUs"])
    for changed in (dict(raw, asks=[[".45", "2"]]), dict(raw, tokenId="other-token"),
                    dict(raw, tickSize=".001"), dict(raw, minOrderSize="10"),
                    dict(raw, verification=dict(raw["verification"], tickSize=None))):
        value = decision_book(changed)
        assert value["freshnessSource"] == "market_stream"
        assert not fresh(value, NOW)


def test_real_feed_accepts_offline_full_snapshot_and_new_sell_invalidates_proof(env, monkeypatch):
    monkeypatch.setattr("arbitrage_live_v2.marketdata.Feed.now_us", lambda self: NOW)
    feed = Feed(env.core, env.store)
    market = feed.market = snapshot()["market"]
    feed.clock = dict(status="synced", uncertaintyUs=100_000, atUs=NOW)
    feed.stop_event = asyncio.Event()
    calls = []

    def get(request):
        calls.append(str(request.url))
        assert "authorization" not in request.headers and "no-cache" in request.headers["cache-control"]
        side = "UP" if request.url.params["token_id"] == "10001" else "DOWN"
        return httpx.Response(200, json=response_book(side), headers=headers())

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(get)) as feed.http:
            await asyncio.gather(*(feed._refresh_book(market, side) for side in ("UP", "DOWN")))

    asyncio.run(run())
    assert len(calls) == 2
    assert all(fresh(b, NOW) for b in feed.snapshot(NOW)["books"].values())
    assert all(b["rawSourceUs"] == NOW - 5_000_000 for b in feed.snapshot(NOW)["books"].values())
    from arbitrage_live_v2 import incident
    snap = feed.snapshot(NOW)
    evidence = incident.public(incident.capture(snap, NOW, env.store.read()['config']), NOW)['books']['UP']
    assert evidence['fresh'] and evidence['freshnessSource'] == 'clob_rest_snapshot'
    assert evidence['rawSourceAgeUs'] == 5000000 and evidence['sourceAgeUs'] == 0
    assert evidence['rest']['status'] == 'confirmed' and 'stream' not in evidence
    feed.book_event(dict(event_type="price_change", timestamp=NOW // 1000,
                         price_changes=[dict(asset_id="10001", side="SELL", price=".41", size="5")]), NOW)
    assert "verification" not in feed.books["UP"]
    assert feed.snapshot(NOW)["books"]["UP"]["freshnessSource"] == "market_stream"
    assert feed.snapshot(NOW)['feed']['askReceipts']['UP'] == dict(sourceUs=NOW, receivedUs=NOW)
    feed.book_event(dict(event_type='price_change', timestamp=NOW//1000+1,
                         price_changes=[dict(asset_id='10001', side='BUY', price='.38', size='2')]), NOW+1000)
    assert feed.snapshot(NOW+1000)['feed']['askReceipts']['UP']['receivedUs'] == NOW


@pytest.mark.parametrize("race", ["new-sell", "same-ms-sell", "new-tick", "new-market", "resubscribe", "stop"])
def test_late_rest_response_cannot_overwrite_newer_stream_or_next_market(env, monkeypatch, race):
    monkeypatch.setattr("arbitrage_live_v2.marketdata.Feed.now_us", lambda self: NOW)
    feed = Feed(env.core, env.store)
    market = feed.market = snapshot()["market"]
    feed.clock = dict(status="synced", uncertaintyUs=100_000, atUs=NOW)
    feed.stop_event = asyncio.Event()
    raw = response_book(source=NOW - 6_000_000)
    feed.book_event(dict(raw, event_type="book"), NOW - 6_000_000)

    async def get(request):
        if race in {"new-sell", "same-ms-sell"}:
            source = NOW - (6_000_000 if race == "same-ms-sell" else 5_000_000)
            feed.book_event(dict(event_type="price_change", timestamp=source//1000,
                                 price_changes=[dict(asset_id="10001", side="SELL", price=".40", size="9")]), NOW)
        elif race == "new-tick":
            feed.book_event(dict(event_type="tick_size_change", timestamp=NOW//1000,
                                 asset_id="10001", new_tick_size=".001"), NOW)
        elif race == "resubscribe":
            feed._clear_books()
            feed.book_event(dict(raw, event_type="book"), NOW)
        elif race == "new-market":
            feed.market, feed.books = deepcopy(market), {}
        else:
            feed.stop_event.set()
        return httpx.Response(200, json=response_book(), headers=headers())

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(get)) as feed.http:
            await feed._refresh_book(market, "UP")

    asyncio.run(run())
    if race == "new-market":
        assert not feed.books
    else:
        assert "verification" not in feed.books["UP"]
        if race in {"new-sell", "same-ms-sell"}:
            assert feed.books["UP"]["asks"] == [("0.40", "9")]
        elif race == "new-tick":
            assert feed.books["UP"]["tickSize"] == "0.001"


def test_http_date_retains_second_precision_and_never_uses_local_now():
    raw = response_book()
    evidence = proof(raw, before_us=NOW + 800_000, after_us=NOW + 900_000)
    book = dict(verified(), sourceUs=int(raw["timestamp"])*1000, verification=evidence)
    value = decision_book(book)
    assert value["sourceUs"] == NOW and value["receivedUs"] == NOW + 900_000
    assert fresh(value, NOW + 1_999_999)
    assert not fresh(value, NOW + 2_000_001)


@pytest.mark.parametrize("fault", ["cached", "timeout", "version"])
def test_failed_recheck_does_not_extend_evidence_or_hide_reason(env, monkeypatch, fault):
    monkeypatch.setattr("arbitrage_live_v2.marketdata.Feed.now_us", lambda self: NOW + 500_000)
    feed = Feed(env.core, env.store)
    market = feed.market = snapshot()["market"]
    feed.clock = dict(status="synced", uncertaintyUs=100_000, atUs=NOW)
    feed.stop_event = asyncio.Event()
    raw = response_book()
    feed.book_event(dict(raw, event_type="book"), NOW)
    feed.books["UP"]["verification"] = proof(raw)
    feed.book_checks["UP"] = dict(status="confirmed", lastConfirmedUs=NOW)

    async def get(request):
        if fault == "timeout":
            raise httpx.ReadTimeout("SYNTHETIC_SECRET")
        if fault == "version":
            return httpx.Response(200, json=response_book(source=NOW - 6_000_000), headers=headers())
        return httpx.Response(200, json=raw, headers=dict(headers(), **{"CF-Cache-Status": "HIT"}))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(get)) as feed.http:
            await feed._refresh_book(market, "UP")

    asyncio.run(run())
    check = feed.book_checks["UP"]
    assert check["status"] == ("superseded" if fault == "version" else "blocked") and check["lastConfirmedUs"] == NOW
    assert check["reasonCode"] == {"cached": "cache", "timeout": "request", "version": "newer_stream"}[fault]
    if fault == 'timeout':
        assert check['failureCode'] == 'timeout' and check['rttUs'] >= 0
    if fault != "version":
        assert check["retryCount"] == 1 and check["nextRetryUs"] > NOW + 500_000
    assert "SYNTHETIC_SECRET" not in check.get("error", "")
    if fault == "version":
        assert check["versionLagUs"] == 1_000_000 and "error" not in check
    value = feed.snapshot(NOW + 2_000_001)["books"]["UP"]
    assert value["verification"]["receivedUs"] == NOW and not fresh(value, NOW + 2_000_001)


@pytest.mark.parametrize("fault", ["format", "future"])
def test_invalid_snapshot_time_is_precise_and_not_misreported_as_proxy(env, monkeypatch, fault):
    monkeypatch.setattr("arbitrage_live_v2.marketdata.Feed.now_us", lambda self: NOW)
    feed = Feed(env.core, env.store)
    market = feed.market = snapshot()["market"]
    feed.clock = dict(status="synced", uncertaintyUs=100_000, atUs=NOW)
    feed.stop_event = asyncio.Event()
    raw = response_book()
    raw["timestamp"] = "SYNTHETIC_SECRET" if fault == "format" else str((NOW+2_000_000)//1000)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=raw, headers=headers()))) as feed.http:
            await feed._refresh_book(market, "UP")

    asyncio.run(run())
    check = feed.book_checks["UP"]
    assert check["status"] == "blocked" and check["reasonCode"] == "version_" + fault
    assert "代理" not in check["error"] and "SYNTHETIC_SECRET" not in json.dumps(check)
    assert not feed.books
    if fault == "future":
        assert check["sourceOffsetUs"] == 2_000_000


def test_compensated_book_time_uses_residual_error_instead_of_raw_local_skew():
    from arbitrage_live_v2.time_sync import evaluate
    samples = [dict(source="binance",status="ok",offsetLowerUs=378853,offsetUpperUs=478364),
               dict(source="clob",status="ok",offsetLowerUs=-426231,offsetUpperUs=819840)]
    clock = evaluate(samples,at_us=NOW)
    corrected = NOW + clock["estimatedOffsetUs"]
    raw = response_book()
    raw["timestamp"] = str((NOW+293000)//1000)
    options = dict(market=snapshot()["market"],token="10001",before_us=corrected-100000,
                   after_us=corrected,elapsed_us=100000,clock=clock)
    proof = snapshot_proof(raw,headers(corrected),**options)
    assert proof["rawSourceUs"] == NOW+293000
    raw["timestamp"] = str((corrected+clock["uncertaintyUs"]+1000)//1000)
    with pytest.raises(Rejected):
        snapshot_proof(raw,headers(corrected),**options)


def test_bid_cannot_rescue_expired_asks_and_tick_invalidates_full_proof(env):
    feed = Feed(env.core, env.store)
    feed.market = snapshot()["market"]
    feed.book_event(dict(response_book(), event_type="book"), NOW)
    feed.books["UP"]["verification"] = proof()
    feed.book_event(dict(event_type="price_change", timestamp=(NOW+3_000_000)//1000,
                         price_changes=[dict(asset_id="10001", side="BUY", price=".39", size="50")]), NOW+3_000_000)
    value = feed.snapshot(NOW+3_000_000)["books"]["UP"]
    assert value["receivedUs"] == NOW and not fresh(value, NOW+3_000_000)
    feed.book_event(dict(event_type="tick_size_change", timestamp=NOW//1000, asset_id="10001", new_tick_size=".001"), NOW)
    assert "verification" not in feed.books["UP"]
    assert not fresh(feed.snapshot(NOW)["books"]["UP"], NOW)


@pytest.mark.parametrize("sizing", ["fixed", "martin11"])
def test_verified_quiet_snapshot_passes_shared_probe_and_mock_execution_once(env, sizing):
    env.feed.value["books"] = {side: verified(side) for side in ("UP", "DOWN")}
    activate(env, sizing=sizing, live=True)
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    assert env.transport.posts == 1
    order = next(iter(env.store.read()["orders"].values()))
    evidence = order["comparisonEvidence"]["submissionSnapshot"]["books"]["UP"]
    assert evidence["rawSourceUs"] == NOW-5_000_000 and evidence["sourceUs"] == NOW
    assert evidence["verification"]["kind"] == "clob_rest_snapshot"
    env.engine.tick(env.feed.value, NOW)
    assert env.transport.posts == 1


def test_expired_confirmation_after_signing_is_blocked_before_mock_send(env):
    env.feed.value["books"] = {side: verified(side) for side in ("UP", "DOWN")}
    activate(env, live=True)
    original = env.transport.prepare

    def slow(order):
        value = original(order)
        env.engine.clock = lambda: NOW + 2_000_001
        return value

    env.transport.prepare = slow
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    assert env.transport.posts == 0
    order = next(iter(env.store.read()["orders"].values()))
    assert order["status"] == "REJECTED" and "完整盘口核验" in order["reason"]


def test_rest_and_fee_workers_do_not_block_ws_and_pong_does_not_refresh_asks(env, monkeypatch):
    import websockets.asyncio.client

    monkeypatch.setattr("arbitrage_live_v2.marketdata.Feed.now_us", lambda self: NOW)
    market = snapshot()["market"]
    monkeypatch.setattr("arbitrage_live_v2.marketdata.normalize_market", lambda *_: market)
    feed = Feed(env.core, env.store)
    feed.stop_event = asyncio.Event()
    flags = []

    async def worker(*_):
        flags.append("started")
        try:
            await asyncio.Event().wait()
        finally:
            flags.append("cancelled")

    async def get(url):
        return dict(fd=dict(r=".07", e="1"), mts=".01")

    class WS:
        calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def send(self, value):
            assert json.loads(value)["type"] == "market"

        async def recv(self):
            # Real socket reads yield to the event loop. Keep the two HTTP
            # workers suspended while the stream continues to deliver messages.
            await asyncio.sleep(0)
            assert flags.count("started") == 2
            self.calls += 1
            if self.calls == 1:
                return json.dumps(dict(response_book(), event_type="book"))
            assert feed.books["UP"]["sourceUs"] == NOW - 5_000_000
            assert "verification" not in feed.books["UP"]
            if self.calls == 3:
                feed.stop_event.set()
            return "PONG"

    monkeypatch.setattr(websockets.asyncio.client, "connect", lambda *_a, **_k: WS())
    feed.get, feed._verify_books, feed._refresh_fees = get, worker, worker
    asyncio.run(feed._polymarket())
    assert flags.count("started") == 2 and flags.count("cancelled") == 2
    assert feed.health["polymarket_book"]["lastPongUs"] == NOW
    assert not feed.books  # No confirmation survives the subscription's lifetime.


def test_periodic_book_retry_backoff_skips_proxy_request_until_due(env, monkeypatch):
    feed = Feed(env.core, env.store)
    market = feed.market = snapshot()["market"]
    feed.clock = dict(status="synced", uncertaintyUs=100_000, atUs=NOW)
    feed.stop_event = asyncio.Event()
    feed.book_checks["UP"] = dict(status="blocked", nextRetryUs=NOW + 5_000_000, retryCount=2)
    calls = []

    class NoRequest:
        async def get(self, *args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError("periodic verifier retried before backoff elapsed")

    async def run():
        feed.http = NoRequest()
        await feed._refresh_book(market, "UP", periodic=True)

    monkeypatch.setattr("arbitrage_live_v2.marketdata.Feed.now_us", lambda self: NOW)
    asyncio.run(run())
    assert calls == []
