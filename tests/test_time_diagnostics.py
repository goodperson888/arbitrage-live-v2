import asyncio
import json
import threading
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import httpx
import pytest

from arbitrage_live_v2.diagnostics import report
from arbitrage_live_v2.marketdata import Feed
from arbitrage_live_v2.network import NetworkSettings, profile
from arbitrage_live_v2.server import make_server
from arbitrage_live_v2.time_sync import evaluate, sample
from conftest import NOW


def clock_sample(source="binance", *, offset=0, start=NOW, elapsed=100_000, wall_jump=0, headers=None, raw=None):
    unit = 1000 if source == "binance" else 1_000_000
    remote = (start + elapsed // 2 + offset) // unit
    body = raw if raw is not None else {"serverTime": remote} if source == "binance" else remote
    stamps = iter((start, start + elapsed + wall_jump))
    ticks = iter((0, elapsed * 1000))

    def get(request):
        assert not request.url.query  # Binance does not accept a nonce query.
        assert "no-cache" in request.headers["cache-control"]
        assert "authorization" not in request.headers
        return httpx.Response(200, json=body, headers=headers)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(get)) as client:
            return await sample(client, source, "https://public.invalid/time", wall=lambda: next(stamps), monotonic_ns=lambda: next(ticks))

    return asyncio.run(run())


@pytest.mark.parametrize("start", [NOW, NOW + 950_000])
def test_public_millisecond_and_second_precision_intervals(start):
    samples = [clock_sample(source, start=start) for source in ("binance", "clob")]
    result = evaluate(samples, at_us=start + 100_000)
    assert result["status"] == "synced"
    assert result["uncertaintyUs"] == 50_500
    assert result["localErrorBoundUs"] == 51_000
    assert samples[1]["precisionUs"] == 1_000_000
    assert samples[1]["offsetLowerUs"] <= 0 <= samples[1]["offsetUpperUs"]


def interval(source, lower, upper):
    return dict(source=source, status="ok", offsetLowerUs=lower, offsetUpperUs=upper,
                offsetUs=(lower+upper)//2, uncertaintyUs=(upper-lower+1)//2)


@pytest.mark.parametrize("sign", [1, -1])
def test_raw_clock_offset_is_separate_from_compensated_error_bound(sign):
    fine = interval("binance", min(sign*378853, sign*478364), max(sign*378853, sign*478364))
    coarse = interval("clob", -819840, 819840)
    result = evaluate([fine, coarse], at_us=NOW)
    assert result["status"] == "synced" and result["uncertaintyUs"] == 49756
    assert result["localErrorBoundUs"] == 478364
    assert result["measurementUncertaintyUs"] == 49756
    assert result["estimatedOffsetUs"] == (428608 if sign == 1 else -428609)


@pytest.mark.parametrize("bounds,expected", [
    ((378454, 576027, 132262, 1485026), "synced"),
    ((380427, 591421, 82862, 1321424), "synced"),
    ((373045, 581004, -177404, 1061972), "synced"),
    ((378853, 478364, -426231, 819840), "synced"),
    ((376687, 623240, -684313, 561648), "synced"),
])
def test_user_timing_intervals_replay_without_raising_500ms_ceiling(bounds, expected):
    a,b,c,d = bounds
    result = evaluate([interval("binance", a,b), interval("clob", c,d)], at_us=NOW)
    assert result["status"] == expected
    assert result["localErrorBoundUs"] == max(abs(max(a,c)), abs(min(b,d)))
    assert result["uncertaintyUs"] == (min(b,d)-max(a,c)+1)//2
    assert result["toleranceUs"] == 500000
    assert result["reason"] == ("ok" if expected == "synced" else "uncertain")


def test_disagreeing_sources_fail_closed():
    result = evaluate([interval("binance", 100000, 200000), interval("clob", -200000, -100000)], at_us=NOW)
    assert result["status"] == "unreliable" and result["reason"] == "disagree"


def test_compensated_bound_applies_to_books_and_spot_without_changing_source_times(env):
    from arbitrage_live_v2.application_clock import ApplicationClock
    from arbitrage_live_v2.pricing import fresh
    basis = ApplicationClock(wall=lambda: NOW, monotonic_ns=lambda: 0)
    feed = Feed(env.core, env.store, time_basis=basis)
    measured = evaluate([interval("binance", 378853, 478364), interval("clob", -426231, 819840)], at_us=NOW)
    feed.clock = basis.calibrate(measured)
    at = basis.now_us()
    raw = dict(sourceUs=at, receivedUs=at, asks=[[".4", "100"]])
    feed.books, feed.spot = {"UP":dict(raw)}, dict(raw, price=102)
    snap = feed.snapshot(at)
    for book in [snap["books"]["UP"],snap["feed"]["spot"]]:
        assert book["sourceUs"] == at and book["receivedUs"] == at
        assert book["clockUncertaintyUs"] == 49756 and fresh(book, at)
        assert not fresh(book, at+2000001)
        assert not fresh(dict(book,sourceUs=at+49757), at)
    assert feed.books["UP"] == raw
    assert env.core.runtime.book_allowed(__import__('conftest').spec_for(),snap["books"]["UP"], at)


@pytest.mark.parametrize("offset", [-3_000_000, 3_000_000])
def test_stable_positive_and_negative_offsets_can_be_compensated(offset):
    samples = [clock_sample(source, offset=offset) for source in ("binance", "clob")]
    assert all(v["status"] == "skewed" for v in samples)
    assert (samples[0]["offsetUs"] > 0) == (offset > 0)
    assert evaluate(samples, at_us=NOW)["status"] == "synced"


@pytest.mark.parametrize("headers", [{"Age": "5"}, {"CF-Cache-Status": "HIT"}, {"CF-Cache-Status": "STALE"}])
def test_cache_evidence_blocks_instead_of_accusing_system_clock(headers):
    cached = clock_sample(headers=headers)
    assert cached["status"] == "cached"
    assert evaluate([cached, clock_sample("clob")], at_us=NOW)["status"] == "unreliable"


def test_slow_requests_and_wall_clock_adjustment_fail_closed():
    assert clock_sample(elapsed=2_000_000)["status"] == "slow"
    assert clock_sample(wall_jump=-2_000_000)["status"] == "clock_changed"
    assert clock_sample(wall_jump=2_000_000)["status"] == "clock_changed"
    assert clock_sample(elapsed=-1000)["status"] == "clock_changed"
    assert evaluate([clock_sample()], at_us=NOW)["reason"] == "unavailable"


def test_invalid_public_response_does_not_echo_body_or_headers():
    value = clock_sample(raw={"serverTime": "SYNTHETIC_SECRET"}, headers={"Set-Cookie": "SYNTHETIC_SECRET"})
    assert value["status"] == "invalid"
    assert "SYNTHETIC_SECRET" not in json.dumps(value)


def test_expired_clock_health_and_history_are_bounded(env, monkeypatch):
    feed = Feed(env.core, env.store)

    async def no_wait(_):
        pass

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    async def run():
        def get(request):
            from arbitrage_live_v2.common import now_us

            return httpx.Response(200, json={"serverTime": now_us() // 1000} if "binance" in str(request.url) else now_us() // 1000000)

        async with httpx.AsyncClient(transport=httpx.MockTransport(get)) as feed.http:
            for _ in range(15):
                await feed._clock()

    asyncio.run(run())
    assert len(feed.clock["history"]) == 12
    assert all("history" not in v for v in feed.clock["history"])
    snap = feed.snapshot(feed.clock["atUs"] + 45_000_001)
    assert snap["feed"]["timeSync"]["status"] == "expired"
    assert snap["health"]["clock_sync"]["status"] == "blocked"


def test_diagnostics_allowlist_never_reads_ledger_or_account(env, monkeypatch):
    feed = Feed(env.core, env.store)
    samples = [clock_sample(source, offset=3_000_000) for source in ("binance", "clob")]
    feed.clock = evaluate(samples, at_us=NOW)
    feed.clock.update(secret="SYNTHETIC_SECRET", history=[dict(feed.clock, privateKey="SYNTHETIC_SECRET")])
    feed.health["binance"] = dict(status="connected", error="SYNTHETIC_SECRET")
    feed.books = {"UP": dict(sourceUs=NOW + 1000, receivedUs=NOW, account="SYNTHETIC_SECRET")}
    feed.book_checks = {"UP": dict(status="blocked", atUs=NOW, lastConfirmedUs=NOW-1_000_000,
                                   reasonCode="date", error="SYNTHETIC_SECRET")}
    env.engine.feed = feed
    monkeypatch.setattr(env.engine, "state", lambda: pytest.fail("Diagnostics read full account state"))
    monkeypatch.setattr(env.store, "read", lambda: pytest.fail("Diagnostics read ledger"))
    monkeypatch.setattr(env.transport, "wallet", lambda: pytest.fail("Diagnostics contacted account"), raising=False)
    value = report(env.engine)
    raw = json.dumps(value)
    assert value["clock"]["samples"][0]["offsetUs"] > 0
    assert "SYNTHETIC_SECRET" not in raw
    assert not {"orders", "positions", "wallet", "credentialStatus", "csrf", "events"} & value.keys()
    assert value["bookTiming"]["UP"]["sourceUs"] == NOW + 1000
    assert value["bookTiming"]["UP"]["lastCheck"]["reasonCode"] == "date"
    assert value["bookFreshnessPolicyVersion"] == 1


def test_export_requires_local_post_and_csrf_and_preserves_settings(env):
    env.engine.network_settings = NetworkSettings(env.store, profile(), "default", False)
    server = make_server(env.engine, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = build_opener(ProxyHandler({}))
    url = f"http://127.0.0.1:{server.server_port}"
    before = env.store.read()
    try:
        with opener.open(url + "/api/state", timeout=3) as response:
            csrf = json.load(response)["csrf"]
        request = Request(url + "/api/diagnostics/export", data=b"{}", headers={"Content-Type": "application/json"})
        with pytest.raises(HTTPError) as error:
            opener.open(request, timeout=3)
        assert error.value.code == 400
        request.add_header("X-CSRF-Token", csrf)
        with opener.open(request, timeout=3) as response:
            value = json.load(response)["result"]
        assert value["schemaVersion"] == 1
        assert value["connection"]["active"]["proxyUrl"] == "http://127.0.0.1:7890"
        assert not value["liveEnabled"]
        assert env.store.read() == before and env.transport.posts == 0
        with pytest.raises(HTTPError) as error:
            opener.open(url + "/api/diagnostics/export", timeout=3)
        assert error.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
