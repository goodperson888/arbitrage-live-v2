"""Synthetic feeds/accounts only; readiness cannot sign, send, or mutate state."""

from copy import deepcopy
import threading
import time
from types import SimpleNamespace

import pytest

from arbitrage_live_v2.cli import Worker, wallet_sync_due
from arbitrage_live_v2.common import Rejected, canonical
from arbitrage_live_v2.transport import VenueTransport
from conftest import NOW, START, activate, bundle, drain, fill, placed, snapshot, spec_for


def checks(env):
    return {c["id"]: c for c in env.engine.state()["readiness"]["checks"]}


def test_readiness_is_read_only_and_uses_the_same_enable_gates(env):
    activate(env)
    before = env.store.read()
    events = env.store.events()
    state = env.engine.state()
    assert state["readiness"]["status"] == "blocked"
    assert not state["readiness"]["canEnable"]
    assert state["gates"] == [c["message"] for c in state["readiness"]["blockers"]]
    assert env.store.read() == before and env.store.events() == events
    assert not checks(env)["wallet"]["passed"]
    env.engine.sync_wallet()
    state = env.engine.state()
    assert state["readiness"]["status"] == "observe_ready"
    assert state["readiness"]["canEnable"] and not state["liveEnabled"]
    assert not state["orders"] and not env.transport.posts
    env.engine.enable("开启真实交易")
    assert env.engine.state()["readiness"]["status"] == "live_waiting"
    env.engine.pause("用户暂停")
    assert env.engine.state()["readiness"]["status"] == "observe_ready"


def test_no_strategy_or_disabled_live_never_shows_ready(env):
    assert not checks(env)["strategy"]["passed"]
    activate(env)
    env.engine.sync_wallet()
    env.engine.allow_live = False
    assert not checks(env)["process"]["passed"]
    assert not env.engine.state()["readiness"]["canEnable"]


@pytest.mark.parametrize("field", ["clock", "fee", "book", "data", "offline", "settlement", "worker", "error"])
def test_failed_precondition_blocks_ui_and_enable_without_orders(env, field):
    activate(env)
    env.engine.sync_wallet()
    if field == "clock":
        env.feed.value["feed"]["timeSync"]["atUs"] = NOW - 45_000_001
    elif field == "fee":
        env.feed.value["fee"]["atUs"] = NOW - 30_000_001
    elif field == "book":
        env.feed.value["books"]["UP"]["receivedUs"] = NOW - 2_000_001
    elif field == "data":
        env.feed.value["data"]["rows"] = {}
    elif field == "offline":
        env.feed.value["feed"]["status"] = "offline"
    elif field == "settlement":
        env.feed.value["health"]["polymarket_settlement"] = dict(status="reconnecting")
    elif field == "worker":
        env.engine.worker_monitor = lambda: dict(ready=False, message="执行循环已停止")
    else:
        env.engine.error = "执行循环遇到错误"
    r = env.engine.state()["readiness"]
    assert r["status"] == "blocked" and not r["canEnable"]
    with pytest.raises(Rejected):
        env.engine.enable("开启真实交易")
    assert not env.store.read()["orders"] and env.transport.posts == 0


def test_credentials_configured_is_not_account_authentication(env):
    activate(env)
    env.engine.sync_wallet()
    transport = VenueTransport(environ={})
    transport.environ = {"ARB_V2_" + name: "synthetic-not-used" for name in transport.CREDENTIALS}
    env.engine.transport = transport
    assert not checks(env)["account"]["passed"]
    assert not env.engine.state()["readiness"]["canEnable"]
    assert "synthetic-not-used" not in canonical(env.engine.state()).decode()


def test_minimum_preflight_does_not_replace_or_mutate_the_theoretical_probe(env):
    activate(env, "martin11")
    env.engine.configure(dict(baseAmount=None, minOrderPolicy="strict"))
    env.engine.sync_wallet()
    for book in env.feed.value["books"].values():
        book["minOrderSize"] = "5"
    before = env.store.read()
    assert not checks(env)["minimum"]["passed"]
    assert env.engine.state()["readiness"]["canEnable"]
    assert env.store.read() == before
    env.engine.enable("开启真实交易")
    assert env.engine.state()["readiness"]["entryBlockingCount"] == 1
    env.engine.pause()
    env.engine.tick(env.feed.value, NOW)  # Observe still records the shared 1U opportunity.
    assert env.store.read()["probes"]
    assert env.transport.posts == env.transport.prepares == 0


def test_one_executable_side_is_not_permission_to_send_the_other_side(env):
    activate(env)
    env.engine.configure(dict(minOrderPolicy="strict"))
    env.engine.sync_wallet()
    env.feed.value["books"]["UP"]["minOrderSize"] = "100"
    assert checks(env)["minimum"]["passed"]  # DOWN can execute, actual signal is UP.
    env.engine.enable("开启真实交易")
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    assert env.store.read()["probes"] and not env.store.read()["orders"]
    assert env.transport.posts == 0


@pytest.mark.parametrize("failure", ["worker", "settlement", "account", "data"])
def test_readiness_is_rechecked_after_signing(env, failure):
    activate(env, live=True)
    original = env.transport.prepare

    def prepare(order):
        signed = original(order)
        if failure == "worker":
            env.engine.worker_monitor = lambda: dict(ready=False, message="执行循环无响应")
        elif failure == "settlement":
            env.feed.value["health"]["polymarket_settlement"] = dict(status="reconnecting")
        elif failure == "account":
            env.transport.connected = False
        else:
            env.feed.value["data"]["rows"] = {}
        return signed

    env.transport.prepare = prepare
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    order = next(iter(env.store.read()["orders"].values()))
    assert order["status"] == "REJECTED" and order["reserve"] == "0"
    assert env.transport.prepares == 1 and env.transport.posts == 0
    assert env.engine.state()["readiness"]["status"] == "blocked"


def test_minimum_and_data_return_to_ready_without_changing_strategy_or_level(env):
    activate(env, "martin11")
    env.engine.sync_wallet()
    original = deepcopy(env.feed.value)
    env.feed.value["data"]["rows"] = {}
    assert not checks(env)["data"]["passed"]
    env.feed.value = original
    assert env.engine.state()["readiness"]["canEnable"]
    assert env.store.read()["instances"][env.store.read()["active"]]["account"]["step"] == 0


def test_entry_window_is_a_normal_wait_not_an_error(env):
    early = START + 10_000_000
    env.engine.clock = env.transport.clock = lambda: early
    env.feed.value = snapshot(now=early)
    activate(env)
    env.engine.sync_wallet()
    r = env.engine.state()["readiness"]
    assert r["canEnable"] and r["conditionsPassed"]
    assert any("入场窗口" in w for w in r["waits"])
    assert not env.transport.posts


def test_confirmed_position_is_a_wait_and_is_not_charged_twice(env):
    instance, order_id = placed(env)
    env.engine.apply_report(order_id, dict(terminal=True, fills=[fill()], originalQuantity="2"))
    with env.store.transaction() as s:
        s["instances"][instance]["config"]["maxExposure"] = "2"
    env.engine.sync_wallet()  # A confirmed fill invalidates the previous balance snapshot.
    state = env.engine.state()
    assert state["readiness"]["status"] == "live_waiting"
    assert checks(env)["risk"]["passed"]
    assert any("已有真实持仓" in w for w in state["readiness"]["waits"])
    assert not state["readiness"]["canEnable"]  # Already explicitly enabled.


def test_unknown_is_a_recovery_blocker_and_does_not_advance_the_level(env):
    env.transport.fail_submit = True
    instance, _ = placed(env, "martin11")
    r = env.engine.state()["readiness"]
    assert r["status"] == "blocked" and not r["canEnable"]
    assert not checks(env)["orders"]["passed"]
    assert env.store.read()["instances"][instance]["account"]["step"] == 0
    assert env.transport.posts == 1


@pytest.mark.parametrize("mode", ["A5", "C", "window", "engulfing", "P"])
def test_data_inspection_uses_shared_selectors_without_state_changes(env, mode):
    spec = spec_for(mode)
    data = snapshot(spec)
    before = deepcopy(data)
    assert env.core.data_status(spec, data["market"], data["feed"], data["data"], NOW)["ready"]
    if mode in {"window", "engulfing"}:
        data["data"]["five"] = {}
    elif mode == "A5":
        data["feed"]["opens"] = {}
    else:
        data["data"]["rows"] = {}
    assert not env.core.data_status(spec, data["market"], data["feed"], data["data"], NOW)["ready"]
    assert env.core.data_status(spec, before["market"], before["feed"], before["data"], NOW)["ready"]


def test_existing_signal_window_does_not_require_a_new_trigger(env):
    spec = spec_for("window", gapReset=False)
    data = snapshot(spec)
    data["data"]["five"] = {}
    account = dict(window=dict(side="UP", expiresUs=NOW + 300_000_000))
    assert env.core.data_status(spec, data["market"], data["feed"], data["data"], NOW, account)["ready"]
    assert not env.core.data_status(spec, data["market"], data["feed"], data["data"], NOW + 300_000_000, account)["ready"]


def test_ema_warmup_and_future_rows_are_not_mistaken_for_ready(env):
    spec = spec_for(emaMinutes=60)
    data = snapshot(spec)
    data["data"]["ema"] = {}
    assert not env.core.data_status(spec, data["market"], data["feed"], data["data"], NOW)["ready"]
    data = snapshot()
    for rows in data["data"]["rows"].values():
        rows[0]["receivedUs"] = NOW + 1
    assert not env.core.data_status(spec_for(), data["market"], data["feed"], data["data"], NOW)["ready"]


def test_worker_uses_monotonic_liveness_not_wall_clock(env, monkeypatch):
    worker = Worker(env.engine, env.feed)
    worker.decision_thread = SimpleNamespace(is_alive=lambda: True)
    worker.last_decision_ns = 5_000_000_000
    monkeypatch.setattr("arbitrage_live_v2.cli.time.monotonic_ns", lambda: 5_500_000_000)
    assert worker.health()["ready"]
    monkeypatch.setattr("arbitrage_live_v2.cli.time.monotonic_ns", lambda: 8_000_000_001)
    assert not worker.health()["ready"]
    worker.last_decision_ns = 8_000_000_001
    worker.decision_thread = SimpleNamespace(is_alive=lambda: False)
    assert not worker.health()["ready"]


def test_skipped_grid_cannot_clear_a_previous_decision_error(env, monkeypatch):
    worker = Worker(env.engine, env.feed)
    env.transport.connected = False  # No automatic account job in this worker test.
    skipped, allow_success, recovered = threading.Event(), threading.Event(), threading.Event()
    calls = 0

    def tick():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("synthetic decision error")
        if not allow_success.is_set():
            skipped.set()
            return False
        recovered.set()
        return True

    monkeypatch.setattr(env.engine, "tick", tick)
    worker.start()
    try:
        assert skipped.wait(2)
        assert env.engine.error is not None and not worker.health()["ready"]
        allow_success.set()
        assert recovered.wait(2)
        # The event precedes the worker's own success bookkeeping.
        for _ in range(20):
            if env.engine.error is None:
                break
            time.sleep(.01)
        assert env.engine.error is None and worker.health()["ready"]
        assert not env.engine.live_enabled
    finally:
        worker.close()


def test_fixed_and_martin11_share_readiness_without_changing_the_bundle(env):
    for sizing in ("fixed", "martin11"):
        b = bundle(env.core, spec_for("A5"), sizing=sizing)
        original = deepcopy(b)
        env.engine.import_bundle(canonical(b))
        env.engine.activate(b["contentHash"])
        env.engine.configure(dict(baseAmount="3"))
        env.engine.sync_wallet()
        assert env.engine.state()["readiness"]["canEnable"]
        assert env.store.read()["bundles"][b["contentHash"]] == original
    assert env.transport.posts == 0


def test_wallet_sync_schedule_waits_until_snapshot_near_expiry():
    state = {"wallet": {"atUs": 1_000_000}, "config": {"maxWalletAgeUs": 15_000_000}}
    assert not wallet_sync_due(state, 6_000_000)
    assert wallet_sync_due(state, 11_000_001)
    state["wallet"]["atUs"] = 0
    assert wallet_sync_due(state, 6_000_000)


def test_wallet_sync_schedule_prefers_active_instance_limit():
    state = {"active": "i", "wallet": {"atUs": 1_000_000},
             "config": {"maxWalletAgeUs": 15_000_000},
             "instances": {"i": {"config": {"maxWalletAgeUs": 30_000_000}}}}
    assert not wallet_sync_due(state, 20_000_000)
    assert wallet_sync_due(state, 26_000_001)
