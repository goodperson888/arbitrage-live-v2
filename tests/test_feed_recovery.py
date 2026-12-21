"""Deterministic public-client failures only; no external or account I/O."""

import asyncio
from copy import deepcopy
import json

import httpx
import pytest

from arbitrage_live_v2.application_clock import ApplicationClock
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.diagnostics import report
from arbitrage_live_v2.feed_recovery import PublicRecovery, public_view
from arbitrage_live_v2.marketdata import Feed
from conftest import NOW, activate, drain, placed, snapshot


def policy():
    ticks = [0]
    recovery = PublicRecovery(monotonic=lambda: ticks[0])
    recovery.session_started()
    return recovery, ticks


def fail(recovery, channel="binance", count=3, code="timeout"):
    for _ in range(count):
        recovery.observe(channel, failure=dict(failureCode=code))


def test_requires_both_duration_and_three_failures():
    recovery, ticks = policy()
    fail(recovery, count=2)
    ticks[0] = 120
    assert recovery.due() is None
    fail(recovery, count=1)
    assert recovery.due() == "binance_transport"
    recovery, ticks = policy()
    fail(recovery)
    ticks[0] = 59.999
    assert recovery.due() is None
    ticks[0] = 60
    assert recovery.due() == "binance_transport"


@pytest.mark.parametrize("code", ["validation", "format", "http", "unknown"])
def test_non_network_failure_never_rotates_clients(code):
    recovery, ticks = policy()
    fail(recovery)
    recovery.observe("binance", failure=dict(failureCode=code, httpStatus=429))
    ticks[0] = 600
    assert recovery.due() is None and not recovery.snapshot()["failures"]


@pytest.mark.parametrize("code", ["timeout", "proxy", "connect", "protocol"])
def test_known_network_failures_can_rebuild(code):
    recovery, ticks = policy()
    fail(recovery, code=code)
    ticks[0] = 60
    assert recovery.due() == "binance_transport"


def test_success_resets_only_the_relevant_streak_and_ignores_idle_settlement():
    recovery, ticks = policy()
    fail(recovery)
    fail(recovery, "polymarket_book")
    fail(recovery, "polymarket_settlement")
    recovery.observe("binance", success=True)
    ticks[0] = 100
    assert recovery.due() == "polymarket_book_transport"
    recovery.observe("polymarket_book", success=True)
    assert recovery.due() is None and not recovery.snapshot()["failures"]


def test_cooldown_new_session_and_result_use_monotonic_not_wall_clock():
    recovery, ticks = policy()
    fail(recovery)
    ticks[0] = 60
    recovery.begin("automatic", recovery.due(), NOW)
    recovery.session_started()
    assert not recovery.snapshot()["failures"]
    fail(recovery, "clock_sync")
    ticks[0] = 179
    assert recovery.due() is None
    assert recovery.snapshot()["cooldownRemainingSeconds"] == 1
    ticks[0] = 180
    assert recovery.due() == "clock_sync_transport"
    # Even a backward UTC correction cannot change cooldown/duration.
    recovery.begin("automatic", recovery.due(), NOW - 10_000_000)
    assert recovery.snapshot()["recent"][0]["result"] == "failed"
    assert recovery.snapshot()["recent"][0]["durationMs"] == 120_000
    recovery.session_started()
    ticks[0] = 181
    recovery.recovered(NOW - 9_000_000)
    value = recovery.snapshot()
    assert value["automaticAttempts"] == 2 and value["recoveries"] == 1
    assert value["recent"][-1]["durationMs"] == 1000 and not value["awaitingEvidence"]


def test_manual_reconnect_supersedes_recovery_and_stopping_does_not_claim_success():
    recovery, ticks = policy()
    recovery.begin("automatic", "binance_transport", NOW)
    ticks[0] = 5
    recovery.begin("manual", "manual", NOW + 5_000_000)
    assert recovery.history[0]["result"] == "interrupted"
    recovery.stopped(NOW + 6_000_000)
    value = recovery.snapshot()
    assert value["status"] == "offline" and value["recent"][-1]["result"] == "stopped"
    assert value["automaticAttempts"] == 1 and value["recoveries"] == 0


def test_bounded_history_and_diagnostic_allowlist(env):
    recovery, ticks = policy()
    for i in range(12):
        recovery.begin("automatic", "book_snapshot_up_transport", NOW + i * 1_000_000)
        recovery.session_started()
        ticks[0] += 1
        recovery.recovered(NOW + (i + 1) * 1_000_000)
    raw = recovery.snapshot()
    assert len(raw["recent"]) == 8 and len(recovery.events) <= 16
    raw["secret"] = "SYNTHETIC_SECRET"
    raw["recent"][-1].update(error="SYNTHETIC_SECRET", path="SYNTHETIC_SECRET")
    raw["failures"] = [dict(channel="SYNTHETIC_SECRET", consecutiveFailures=8)]
    env.feed.value["feed"]["publicRecovery"] = raw
    value = report(env.engine)["publicRecovery"]
    assert value == public_view(raw) and value["version"] == 4
    assert all(item['scope'] == 'public' for item in value['recent'])
    assert value["recent"][-1]["reason"] == "UP完整盘口请求持续连接失败"
    assert "SYNTHETIC_SECRET" not in json.dumps(value)


@pytest.mark.parametrize("enabled", [False, True])
def test_automatic_rebuild_joins_old_tasks_waits_for_evidence_and_preserves_every_account(env, monkeypatch, enabled):
    instance = activate(env, sizing="martin11")
    with env.store.transaction() as state:
        state["instances"][instance]["account"].update(step=3, cyclePnl="-7", cycleInvested="7")
        state["orders"]["unknown-fixture"] = dict(id="unknown-fixture", status="UNKNOWN", reserve="8")
    before = env.store.read()
    feed = Feed(env.core, env.store, proxy="http://127.0.0.1:7897",
                time_basis=ApplicationClock(wall=lambda: NOW, monotonic_ns=lambda: 0))
    env.engine.feed = feed
    env.engine.live_enabled = enabled
    ticks = [0]
    feed.recovery.monotonic = lambda: ticks[0]
    clients, closed, started, canceled = [], [], [], []

    class Client:
        def __init__(self, **options):
            assert options["proxy"] == feed.proxy and options["trust_env"] is False
            clients.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            assert len(canceled) == len(clients) // 2 * 4
            closed.append(self)

    async def channel():
        generation = feed.recovery.generation
        started.append(generation)
        try:
            await asyncio.Event().wait()
        finally:
            if generation == 1:
                # Simulate a final old worker write during cancellation.
                feed.market, feed.books = snapshot()["market"], snapshot()["books"]
            canceled.append(generation)

    async def until(predicate):
        while not predicate():
            await asyncio.sleep(.001)

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr("arbitrage_live_v2.marketdata.CHECK_SECONDS", .001)
    for name in ("_clock", "_binance", "_polymarket", "_settlements"):
        monkeypatch.setattr(feed, name, channel)

    async def run():
        task = asyncio.create_task(feed.run())
        try:
            await asyncio.wait_for(until(lambda: len(started) == 4), 1)
            for _ in range(3):
                feed._health("binance", "reconnecting", failure=dict(failureCode="timeout"))
            ticks[0] = 61
            await asyncio.wait_for(until(lambda: len(started) == 8), 1)
            assert closed == clients[:2][::-1] and canceled == [1] * 4
            value = feed.snapshot()
            assert value["market"] is None and not value["books"] and not value["fee"]
            assert value["feed"]["timeSync"]["status"] != "synced"
            assert value["feed"]["publicRecovery"]["awaitingEvidence"]
            assert feed.recovery.snapshot()["automaticAttempts"] == 1
            # Fresh clock, market, books and fees alone are insufficient: spot
            # must be received again. This never renews evidence from old data.
            data = snapshot()
            with feed.lock:
                feed.market, feed.books, feed.fee = (deepcopy(data[k]) for k in ("market", "books", "fee"))
                feed.clock = deepcopy(data["feed"]["timeSync"])
            await asyncio.sleep(.01)
            assert feed.recovery.recoveries == 0
            ticks[0] = 63
            with feed.lock:
                feed.spot = deepcopy(data["feed"]["spot"])
            await asyncio.wait_for(until(lambda: feed.recovery.recoveries == 1), 1)
            last = feed.snapshot()["feed"]["publicRecovery"]["recent"][-1]
            assert last["result"] == "recovered" and last["durationMs"] == 2000
            assert env.engine.live_enabled is enabled
            assert env.store.read() == before and env.transport.posts == env.transport.prepares == 0
            events = [e for e in env.store.events() if e["type"].startswith("PUBLIC_FEED_RECOVERY_")]
            assert {e["details"]["result"] for e in events} == {"rebuilding", "recovered"}
        finally:
            feed.stop_event.set()
            await asyncio.wait_for(task, 1)
        assert closed == clients[:2][::-1] + clients[2:4][::-1] and canceled == [1] * 4 + [2] * 4
        assert not [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]

    asyncio.run(run())
    assert not feed.running and feed.loop is None


def test_recovery_pending_blocks_even_a_fresh_snapshot_without_revoking_authorization(env):
    activate(env, live=True)
    env.feed.value["feed"]["publicRecovery"] = dict(generation=2, awaitingEvidence=True)
    status = env.engine.state()["readiness"]
    assert any(c["id"] == "public" for c in status["blockers"])
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    assert not env.store.read()["orders"] and env.transport.posts == env.transport.prepares == 0
    assert env.engine.live_enabled


def test_rebuild_during_signing_rejects_old_generation_before_mock_post(env):
    instance = activate(env, sizing="martin11", live=True)
    env.feed.value["feed"]["publicRecovery"] = dict(generation=1, awaitingEvidence=False)
    original = env.transport.prepare

    def prepare(order):
        value = original(order)
        env.feed.value["feed"]["publicRecovery"]["generation"] = 2
        return value

    env.transport.prepare = prepare
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    order = next(iter(env.store.read()["orders"].values()))
    assert order["publicGeneration"] == 1 and order["status"] == "REJECTED"
    assert "公共连接已重建" in order["reason"] and env.transport.posts == 0
    assert env.store.read()["instances"][instance]["account"]["step"] == 0


def test_recovery_never_unblocks_an_unknown_order_or_reenables_stopped_live(env):
    env.transport.fail_submit = True
    instance, order_id = placed(env, sizing="martin11")
    assert env.store.read()["orders"][order_id]["status"] == "UNKNOWN"
    assert not env.engine.live_enabled
    env.feed.value["feed"]["publicRecovery"] = dict(generation=2, awaitingEvidence=False, status="recovered")
    with pytest.raises(Rejected):
        env.engine.enable("开启真实交易")
    assert not env.engine.live_enabled and env.transport.posts == 1
    assert env.store.read()["instances"][instance]["account"]["step"] == 0
