import asyncio
import json
import time
import threading
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import httpx
import pytest

from arbitrage_live_v2.application_clock import ApplicationClock
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.diagnostics import report
from arbitrage_live_v2.feed_health import connectivity, failure_info, public_channel
from arbitrage_live_v2.marketdata import Feed
from arbitrage_live_v2.network import NetworkSettings, profile
from arbitrage_live_v2.server import make_server
from conftest import NOW, activate, snapshot


@pytest.mark.parametrize("error,code", [
    (httpx.ReadTimeout("SYNTHETIC_SECRET"), "timeout"),
    (TimeoutError("SYNTHETIC_SECRET"), "timeout"),
    (httpx.ProxyError("SYNTHETIC_SECRET"), "proxy"),
    (httpx.ConnectError("SYNTHETIC_SECRET"), "connect"),
    (ConnectionError("SYNTHETIC_SECRET"), "connect"),
    (Rejected("SYNTHETIC_SECRET"), "validation"),
    (ValueError("SYNTHETIC_SECRET"), "format"),
    (RuntimeError("SYNTHETIC_SECRET"), "unknown"),
])
def test_failure_categories_do_not_export_provider_text(error, code):
    value = public_channel(dict(status="reconnecting", phase="market_lookup", **failure_info(error),
                                error="SYNTHETIC_SECRET", path="SYNTHETIC_SECRET"))
    assert value["failureCode"] == code and value["phaseLabel"] == "查询当前五分钟市场"
    assert "SYNTHETIC_SECRET" not in json.dumps(value)


def test_http_category_and_unknown_phase_are_allowlisted():
    response = httpx.Response(503, request=httpx.Request("GET", "https://example.invalid/SYNTHETIC_SECRET"))
    error = httpx.HTTPStatusError("SYNTHETIC_SECRET", request=response.request, response=response)
    value = public_channel(dict(status="reconnecting", phase="SYNTHETIC_SECRET", **failure_info(error),
                                attempts=5, lastSuccessUs=NOW, nextRetryUs=NOW + 1_000_000))
    assert value["httpStatus"] == 503 and value["failureCode"] == "http"
    assert value["attempts"] == 5 and value["lastSuccessUs"] == NOW
    assert "SYNTHETIC_SECRET" not in json.dumps(value)


def test_retry_failure_then_recovery_preserves_state_and_clears_failed_evidence(env):
    feed = Feed(env.core, env.store)
    original = env.store.read()
    feed.market = snapshot()["market"]
    feed.books = snapshot()["books"]
    feed.book_checks = dict(UP=dict(status="confirmed"))
    attempts = []

    async def run():
        feed.stop_event = asyncio.Event()

        async def job():
            attempts.append(1)
            if len(attempts) == 1:
                feed._phase("polymarket_book", "market_lookup")
                raise httpx.ReadTimeout("SYNTHETIC_SECRET")
            value = feed.health["polymarket_book"]
            assert value["consecutiveFailures"] == 1 and value["attempts"] == 2
            assert value["failureCode"] == "timeout" and value["lastFailureUs"] > 0
            assert not feed.books and not feed.book_checks
            feed._health("polymarket_book", "connected", success=True, phase="stream_receive")
            feed.stop_event.set()

        await asyncio.wait_for(feed._retry("polymarket_book", job), timeout=3)

    asyncio.run(run())
    value = feed.health["polymarket_book"]
    assert value["consecutiveFailures"] == 0 and value["lastSuccessUs"] > 0
    assert not {"error", "failureCode", "nextRetryUs"} & value.keys()
    assert env.store.read() == original and env.transport.posts == 0


def test_stop_interrupts_retry_backoff_instead_of_waiting_for_delay(env):
    feed = Feed(env.core, env.store)

    async def run():
        feed.stop_event = asyncio.Event()

        async def broken():
            feed.stop_event.set()
            raise ConnectionError("synthetic offline proxy")

        await asyncio.wait_for(feed._retry("binance", broken), timeout=.5)

    started = time.monotonic()
    asyncio.run(run())
    assert time.monotonic() - started < .5


def test_no_due_settlement_does_not_claim_a_successful_platform_request(env, monkeypatch):
    feed = Feed(env.core, env.store)

    async def forbidden(*_):
        pytest.fail("idle settlement requested a public or account endpoint")

    async def no_wait(*_):
        pass

    monkeypatch.setattr(feed, "get", forbidden)
    monkeypatch.setattr(asyncio, "sleep", no_wait)
    asyncio.run(feed._settlements())
    assert feed.health["polymarket_settlement"]["status"] == "idle"
    assert "lastSuccessUs" not in feed.health["polymarket_settlement"]


def test_report_distinguishes_shared_timeout_from_clock_error_and_preserves_expired_market(env, monkeypatch):
    now = NOW + 12 * 60 * 60 * 1_000_000
    feed = Feed(env.core, env.store, proxy="http://127.0.0.1:7897",
                time_basis=ApplicationClock(wall=lambda: now, monotonic_ns=lambda: 0))
    feed.running = True
    feed.market = snapshot()["market"]
    feed.clock = dict(status="unreliable", reason="unavailable", atUs=now, uncertaintyUs=1_000_000,
                      samples=[dict(source=s, status="unavailable", failureCode="timeout") for s in ("binance", "clob")])
    feed.health = {k: dict(status="reconnecting", failureCode="timeout", phase="market_lookup",
                          attempts=19, consecutiveFailures=12, lastFailureUs=now, error="SYNTHETIC_SECRET")
                   for k in ("binance", "polymarket_book")}
    env.engine.feed = feed
    env.engine.clock = lambda: now
    monkeypatch.setattr(env.store, "read", lambda: pytest.fail("public report read the account ledger"))
    value = report(env.engine)
    assert value["publicFeedPolicyVersion"] == 1 and value["connectivity"]["code"] == "public_timeouts"
    assert value["marketTiming"]["current"] is False and value["marketTiming"]["expiredUs"] > 11 * 3600 * 1_000_000
    assert value["channels"]["polymarket_book"]["failureCode"] == "timeout"
    assert value["channels"]["binance"]["consecutiveFailures"] == 12
    assert "SYNTHETIC_SECRET" not in json.dumps(value)
    feed.clock.update(status="synced", samples=[])
    assert connectivity({}, feed.clock, online=True)["code"] == "checking"
    assert connectivity({}, feed.clock, online=False)["code"] == "offline"


@pytest.mark.parametrize('route', [None, profile('direct'), profile(proxy_url='http://127.0.0.1:8899')])
def test_public_reconnect_replaces_clients_and_joins_old_tasks_without_account_io(env, monkeypatch, route):
    feed = Feed(env.core, env.store, proxy="http://127.0.0.1:7897")
    clients, closed, started, canceled = [], [], [], []
    before = env.store.read()

    class Client:
        def __init__(self, **options):
            assert options["proxy"] == feed.proxy and options["trust_env"] is False
            clients.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            closed.append(self)

    async def channel():
        started.append(1)
        try:
            await asyncio.Event().wait()
        finally:
            canceled.append(1)

    async def until(predicate):
        while not predicate():
            await asyncio.sleep(.001)

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    for name in ("_clock", "_binance", "_polymarket", "_settlements"):
        monkeypatch.setattr(feed, name, channel)

    async def run():
        task = asyncio.create_task(feed.run())
        await asyncio.wait_for(until(lambda: len(clients) == 2 and len(started) == 4), timeout=1)
        feed.market, feed.books, feed.fee = snapshot()["market"], snapshot()["books"], snapshot()["fee"]
        assert feed.http is not feed.clock_http
        result = await asyncio.to_thread(feed.request_reconnect, profile=route)
        assert result["queued"] and not result["liveEnabled"]
        assert feed.market is None and not feed.books and feed.fee is None
        await asyncio.wait_for(until(lambda: len(clients) == 4 and len(started) == 8), timeout=1)
        assert feed.proxy == (route['proxyUrl'] if route else 'http://127.0.0.1:7897')
        assert feed.http is clients[2] and feed.clock_http is clients[3]
        assert closed == clients[:2][::-1] and len(canceled) == 4
        feed.stop_event.set()
        await asyncio.wait_for(task, timeout=1)
        assert closed == clients[:2][::-1] + clients[2:4][::-1] and len(canceled) == 8
        assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]

    asyncio.run(run())
    assert not feed.running and feed.loop is None and feed.reconnect_requests == 1
    assert env.store.read() == before and env.transport.posts == 0
    with pytest.raises(Rejected, match="公共行情线程未运行"):
        feed.request_reconnect()


def test_host_reconnect_revokes_live_sends_but_preserves_level_unknown_and_cycle(env, monkeypatch):
    instance = activate(env, sizing="martin11")
    with env.store.transaction() as s:
        account = s["instances"][instance]["account"]
        account.update(step=3, cyclePnl="-7", cycleInvested="7")
        s["orders"]["unknown-fixture"] = dict(id="unknown-fixture", status="UNKNOWN", reserve="8")
    before = env.store.read()
    env.engine.network_settings = NetworkSettings(env.store, profile(), "default", True)
    calls = []
    monkeypatch.setattr(env.feed, "request_reconnect", lambda: calls.append(1) or dict(queued=True, liveEnabled=False), raising=False)
    env.engine.live_enabled = True
    assert env.engine.reconnect_public()["queued"]
    assert not env.engine.live_enabled and calls == [1] and env.transport.posts == 0
    after = env.store.read()
    assert after["instances"] == before["instances"] and after["orders"] == before["orders"]
    assert after["config"] == before["config"] and after["positions"] == before["positions"]
    env.engine.network_settings.restart_required = True
    with pytest.raises(Rejected, match="代理配置已变更"):
        env.engine.reconnect_public()
    assert calls == [1]


def test_report_includes_tested_profile_and_failure_codes_but_no_provider_text(env):
    env.engine.network_settings = NetworkSettings(env.store, profile(), "default", True)
    env.engine.network_settings.diagnostic = dict(status="failed", profile=profile(proxy_url="http://127.0.0.1:7897"),
        startedUs=NOW, finishedUs=NOW + 1_000_000,
        results=[dict(id="clob", status="failed", latencyMs=4000, failureCode="timeout", detail="SYNTHETIC_SECRET"),
                 dict(id="binance", status="ok", latencyMs=200), dict(id="SYNTHETIC_SECRET", status="failed")])
    value = report(env.engine)
    diagnostic = value["publicConnectionTest"]
    assert diagnostic["sameAsActive"] is False and len(diagnostic["results"]) == 2
    assert diagnostic["results"][0]["failureCode"] == "timeout"
    assert diagnostic["results"][1]["status"] == "ok"
    assert "SYNTHETIC_SECRET" not in json.dumps(value)


def test_reconnect_http_requires_csrf_and_never_opens_live_or_account(env, monkeypatch):
    calls = []
    env.engine.network_settings = NetworkSettings(env.store, profile(), "default", True)
    monkeypatch.setattr(env.feed, "request_reconnect", lambda: calls.append(1) or dict(queued=True, liveEnabled=False), raising=False)
    server = make_server(env.engine, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    opener = build_opener(ProxyHandler({}))
    address = f"http://127.0.0.1:{server.server_port}"
    try:
        with opener.open(address + "/api/state", timeout=3) as response:
            csrf = json.load(response)["csrf"]
        request = Request(address + "/api/network/reconnect", data=b"{}", headers={"Content-Type": "application/json"})
        with pytest.raises(HTTPError) as error:
            opener.open(request, timeout=3)
        assert error.value.code == 400 and not calls
        request.add_header("X-CSRF-Token", csrf)
        with opener.open(request, timeout=3) as response:
            assert json.load(response)["result"] == dict(queued=True, liveEnabled=False)
        assert calls == [1] and not env.engine.live_enabled and env.transport.posts == 0
        env.engine.network_settings.restart_required = True
        with pytest.raises(HTTPError) as error:
            opener.open(request, timeout=3)
        assert error.value.code == 400 and calls == [1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
