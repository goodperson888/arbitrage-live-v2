from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D

import pytest

from arbitrage_live_v2 import liquidity_guard
from arbitrage_live_v2.common import Rejected, digest
from arbitrage_live_v2.engine import Engine
from arbitrage_live_v2.pricing import quote_budget
from arbitrage_live_v2.store import Store
from arbitrage_live_v2.transport import VenueTransport
from conftest import NOW, MockTransport, SnapshotFeed, activate, drain, fill, placed
from test_transport import SDKStub, request


ZERO_FEE = dict(rate="0", exponent="1")


def test_headroom_counts_all_allowed_levels_and_never_prices_above_cap():
    asks = [[".55", "99999"], [".45", "100"], [".40", "100"]]
    guard = liquidity_guard.evaluate(asks, "68", ".5", ZERO_FEE, dict(depthHeadroomEnabled=True))
    assert guard["allowed"] and guard["eligibleLevels"] == 2
    assert D(guard["availableBudget"]) == D("85")
    assert D(guard["requiredBudget"]) == D("85") and D(guard["usagePct"]) == 80
    # No single level can fill this order; both eligible levels together can.
    quote = quote_budget(asks, "68", ".5", rate="0", exponent="1")
    assert D(quote["worstPrice"]) == D(".45")
    assert D(quote["cost"]) <= 68 and D(quote["cost"]) >= D("67.99")
    asks[1][1] = "99.99"
    assert not liquidity_guard.evaluate(asks, "68", ".5", ZERO_FEE, dict(depthHeadroomEnabled=True))["allowed"]


def test_one_hundred_order_needs_one_twenty_five_and_fees_are_not_added_twice():
    result = liquidity_guard.evaluate([[".5", "250"]], "100", ".5", ZERO_FEE, dict(depthHeadroomEnabled=True))
    assert result["allowed"] and D(result["requiredBudget"]) == 125
    fee = dict(rate=".07", exponent="1")
    result = liquidity_guard.evaluate([[".4", "100"]], "33.344", ".5", fee, dict(depthHeadroomEnabled=True))
    assert result["allowed"] and D(result["availableBudget"]) == D("41.6800")
    assert D(result["usagePct"]) == 80
    # 100% retains only the original full-depth check, without extra headroom.
    assert liquidity_guard.evaluate([[".4", "100"]], "41.68", ".5", fee,
                                    dict(maxDepthUsagePct="100"))["allowed"]


@pytest.mark.parametrize("value", ["0", "100.01", "-1", "nan", "", None])
def test_invalid_depth_usage_cannot_be_saved(env, value):
    activate(env)
    before = env.store.read()
    with pytest.raises(Rejected):
        env.engine.configure(dict(maxDepthUsagePct=value))
    assert env.store.read() == before


def test_preview_save_and_config_hash_share_same_depth_policy(env):
    activate(env)
    before = env.store.read()
    inst = before["instances"][before["active"]]
    draft = env.engine.preview_config(dict(maxDepthUsagePct="62.5"))
    assert draft["executionPolicy"]["maxDepthUsagePct"] == "62.5"
    assert draft["configHash"] != inst["configHash"] and env.store.read() == before
    env.engine.configure(dict(maxDepthUsagePct="62.5"))
    state = env.engine.state()
    assert state["executionPolicy"] == state["capital"]["executionPolicy"]
    assert state["config"]["maxDepthUsagePct"] == "62.5"
    assert not state["liveEnabled"]
    assert state["capital"]["suggestedConfig"].get("maxDepthUsagePct", "62.5") == "62.5"


@pytest.mark.parametrize("phase", ["before_sign", "after_sign"])
def test_depth_headroom_is_rechecked_before_signing_and_before_send(env, phase):
    activate(env)
    env.engine.configure(dict(depthHeadroomEnabled=True))
    env.engine.sync_wallet()
    env.engine.enable("开启真实交易")
    original = env.transport.prepare

    def reduce_depth():
        # Enough for the 2U order, insufficient for its 2.5U headroom.
        for book in env.feed.value["books"].values():
            book["asks"] = [[".4", "5.5"]]

    if phase == "before_sign":
        env.engine.enqueue = lambda *_: None
        env.engine.tick(env.feed.value, NOW)
        key = next(iter(env.store.read()["orders"]))
        reduce_depth()
        env.engine._submit(key)
    else:
        def prepare(order):
            result = original(order)
            reduce_depth()
            return result
        env.transport.prepare = prepare
        env.engine.tick(env.feed.value, NOW)
        drain(env.engine)
        key = next(iter(env.store.read()["orders"]))
    order = env.store.read()["orders"][key]
    assert order["status"] == "REJECTED" and "盘口余量不足" in order["reason"]
    assert order["reserve"] == "0" and env.transport.posts == 0
    assert env.transport.prepares == int(phase == "after_sign")


def test_real_headroom_does_not_change_the_one_dollar_signal_probe(env):
    activate(env, "martin11")
    env.engine.configure(dict(depthHeadroomEnabled=True))
    env.engine.sync_wallet()
    env.engine.enable("开启真实交易")
    for book in env.feed.value["books"].values():
        book["asks"] = [[".4", "5.5"]]
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    state = env.store.read()
    account = state["instances"][state["active"]]["account"]
    assert state["probes"] and not state["orders"]
    assert env.transport.prepares == env.transport.posts == 0
    assert account["step"] == 0 and account["cycleTrades"] == 0 and account["pending"] is None
    assert any(e["type"] == "ATTEMPT" for e in env.store.events())
    assert "盘口余量不足" in state["instances"][state["active"]]["reason"]


def test_sdk_signs_fok_once_and_refuses_an_accidental_fak_signature():
    sdk = SDKStub()
    transport = VenueTransport(client=sdk)
    try:
        prepared = transport.prepare(request())
        assert prepared["orderType"] == "FOK" and sdk.calls[-1][1]["order_type"] == "FOK"
        transport.submit(request())
        assert [x[0] for x in sdk.calls] == ["sign", "post"]
        with pytest.raises(KeyError):
            transport.submit(request())
    finally:
        transport.close()
    sdk = SDKStub()
    original = sdk.create_market_order
    sdk.create_market_order = lambda **kw: replace(original(**kw), order_type="FAK")
    transport = VenueTransport(client=sdk)
    try:
        with pytest.raises(Rejected, match="签名结果与意图不符"):
            transport.prepare(request())
        assert "local" not in transport.prepared and all(x[0] != "post" for x in sdk.calls)
        with pytest.raises(Rejected, match="必须使用FOK"):
            req = request()
            req["execution"]["rules"]["orderType"] = "FAK"
            transport.prepare(req)
    finally:
        transport.close()


def test_fok_can_have_several_price_levels_and_async_confirmations(env):
    _, key = placed(env)
    order = env.store.read()["orders"][key]
    expected = order["execution"]["shares"]
    first = fill(quantity="1.5")
    rest = D(expected) - D("1.5")
    second = fill("trade2", quantity=str(rest))
    second.update(price=".45", principal=str(rest * D(".45")), fee=str(rest * D(".017325")))
    env.engine.apply_report(key, dict(terminal=False, fills=[first], originalQuantity=expected))
    assert env.store.read()["orders"][key]["status"] == "PARTIAL"
    assert env.engine.live_enabled and not env.store.read()["halted"]
    report = dict(terminal=True, fills=[first, second], originalQuantity=expected)
    env.engine.apply_report(key, report)
    before = env.store.read()
    env.engine.apply_report(key, report)
    assert env.store.read() == before
    assert before["orders"][key]["status"] == "FILLED"
    assert D(before["positions"][key]["quantity"]) == D(expected)
    assert env.engine.live_enabled and before["halted"] is None and len(before["fills"]) == 2


@pytest.mark.parametrize("legacy", [False, True])
def test_terminal_partial_fok_halts_but_legacy_fak_keeps_actual_accounting(env, legacy):
    _, key = placed(env)
    if legacy:
        with env.store.transaction() as s:
            s["orders"][key]["execution"]["rules"]["orderType"] = "FAK"
    env.engine.apply_report(key, dict(terminal=True, fills=[fill()], originalQuantity="5"))
    state = env.store.read()
    assert state["orders"][key]["status"] == "PARTIAL_FILLED"
    assert D(state["positions"][key]["cost"]) == D(".8336")
    assert bool(state["halted"]) is not legacy and env.engine.live_enabled is legacy


def test_fok_zero_rejection_does_not_advance_or_replenish(env):
    def reject(order):
        env.transport.posts += 1
        return dict(rejected=True, code="fok_not_filled")
    env.transport.submit = reject
    instance, key = placed(env, "martin11")
    state = env.store.read()
    order, account = state["orders"][key], state["instances"][instance]["account"]
    assert order["status"] == "REJECTED" and order["reserve"] == "0"
    assert "零成交" in order["reason"] and account["step"] == account["cycleTrades"] == 0
    assert account["cash"] == "100" and not state["positions"] and not state["fills"]
    env.engine.tick(env.feed.value, NOW + 1000000)
    drain(env.engine)
    assert env.transport.posts == 1


def test_old_policy_migration_keeps_unresolved_fak_cycle_and_audit(tmp_path, core):
    directory = tmp_path / "ledger"
    store = Store(directory)
    feed, transport = SnapshotFeed(), MockTransport()
    engine = Engine(store, core, feed, transport=transport, allow_live=True, clock=lambda: NOW)
    from types import SimpleNamespace
    host = SimpleNamespace(store=store, core=core, feed=feed, transport=transport, engine=engine)
    instance, key = placed(host, "martin11")
    engine.close()
    with store.transaction() as s:
        s.pop("executionPolicyVersion")
        for config in (s["config"], s["instances"][instance]["config"]):
            config.pop("executionPolicyVersion")
            config.pop("maxDepthUsagePct")
        s["orders"][key]["execution"]["rules"]["orderType"] = "FAK"
        s["instances"][instance]["account"].update(step=3, cyclePnl="-7", cycleInvested="7")
        inst = s["instances"][instance]
        inst["configHash"] = digest(dict(contentHash=inst["contentHash"], overrides=inst["config"],
                                        execution=dict(orderDelayUs=0, feeSource="venue", orderType="FAK")))
        previous_hash = s["instances"][instance]["configHash"]
        old_order = deepcopy(s["orders"][key])
        cycle_id = s["instances"][instance]["account"]["cycleId"]
    old_events = list(store.db.execute("SELECT seq,body,hash FROM events ORDER BY seq"))
    store.close()
    store = Store(directory)
    engine = Engine(store, core, feed, transport=MockTransport(), clock=lambda: NOW)
    try:
        state = store.read()
        inst = state["instances"][instance]
        assert not engine.live_enabled and inst["account"]["step"] == 3
        assert inst["account"]["cycleId"] == cycle_id and inst["account"]["cyclePnl"] == "-7"
        assert inst["config"]["maxDepthUsagePct"] == "80" and inst["configHash"] != previous_hash
        recovered = dict(state["orders"][key], status=old_order["status"])
        assert recovered == old_order and state["orders"][key]["status"] == "UNKNOWN"
        assert list(store.db.execute("SELECT seq,body,hash FROM events WHERE seq<=? ORDER BY seq",
                                     (old_events[-1][0],))) == old_events
        store.verify_events()
        engine.close()
        engine = Engine(store, core, feed, transport=MockTransport(), clock=lambda: NOW)
        assert len([e for e in store.events() if e["type"] == "EXECUTION_CONFIG_MIGRATED"]) == 1
    finally:
        engine.close()
        store.close()
