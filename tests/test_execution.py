from copy import deepcopy
from decimal import Decimal as D
import threading

import pytest

from arbitrage_live_v2.common import Rejected, canonical
from arbitrage_live_v2.engine import Engine
from arbitrage_live_v2.store import Store
from conftest import NOW, START, MockTransport, SnapshotFeed, activate, drain, fill, placed


def test_ack_is_not_fill_partial_is_not_full_and_reports_are_idempotent(env):
    instance, key = placed(env)
    s = env.store.read()
    assert s["orders"][key]["status"] == "ACKNOWLEDGED"
    assert not s["positions"] and s["instances"][instance]["account"]["cash"] == "100"
    env.engine.apply_report(key, dict(terminal=False, fills=[fill(status="MATCHED")], originalQuantity="5"))
    assert not env.store.read()["positions"]
    report = dict(terminal=False, fills=[fill()], originalQuantity="5")
    env.engine.apply_report(key, report)
    env.engine.apply_report(key, report)
    s = env.store.read()
    assert len(s["fills"]) == 1
    assert s["orders"][key]["status"] == "PARTIAL"
    assert D(s["orders"][key]["reserve"]) == D("2") - D(".8336")
    assert s["positions"][key]["quantity"] == "2"
    assert D(s["instances"][instance]["account"]["cash"]) == D("99.1664")
    env.engine.apply_report(key, dict(report, terminal=True))
    s = env.store.read()
    assert s["orders"][key]["status"] == "PARTIAL_FILLED"
    assert s["orders"][key]["reserve"] == "0"
    assert s["instances"][instance]["account"]["pending"] is None
    assert s["instances"][instance]["account"]["step"] == 0


def test_official_win_resets_step_and_holds_for_60_seconds(env):
    instance, key = placed(env, "martin11")
    env.engine.apply_report(key, dict(terminal=True, fills=[fill()], originalQuantity="2"))
    with env.store.transaction() as s:
        s["instances"][instance]["account"].update(
            step=3, window=dict(side="UP", expiresUs=START + 900000000)
        )
    snap = deepcopy(env.feed.value)
    snap["labels"] = {
        snap["market"]["marketId"]: dict(
            winner="UP",
            receivedUs=START + 301000000,
            source="CLOB tokens.winner",
            conditionId=snap["market"]["conditionId"],
        )
    }
    env.engine.tick(snap, START + 359000000)
    assert env.store.read()["positions"][key]["status"] == "OPEN"
    env.engine.tick(snap, START + 360000000)
    s = env.store.read()
    assert s["positions"][key]["status"] == "RESOLVED"
    assert D(s["pnl"]) == D("1.1664")
    a = s["instances"][instance]["account"]
    assert a["step"] == 0 and a["window"] is None and a["wins"] == 1
    assert s["wallet"]["atUs"] == 0  # Payout is not a fabricated available-balance credit.
    before = len([e for e in env.store.events() if e["type"] == "OFFICIAL_SETTLEMENT"])
    env.engine.tick(snap, START + 361000000)
    assert len([e for e in env.store.events() if e["type"] == "OFFICIAL_SETTLEMENT"]) == before


def test_loss_advances_one_step_and_eleventh_failure_stops(env):
    instance, key = placed(env, "martin11")
    env.engine.apply_report(key, dict(terminal=True, fills=[fill()], originalQuantity="2"))
    with env.store.transaction() as s:
        s["instances"][instance]["account"]["step"] = 10
        s["lastTickUs"] = START + 359000000
    snap = deepcopy(env.feed.value)
    snap["labels"] = {
        snap["market"]["marketId"]: dict(
            winner="DOWN",
            receivedUs=START + 301000000,
            source="CLOB tokens.winner",
            conditionId=snap["market"]["conditionId"],
        )
    }
    env.engine.tick(snap, START + 360000000)
    a = env.store.read()["instances"][instance]["account"]
    assert a["stopped"] and a["failureStopped"] and a["capLossCycles"] == 1
    assert a["step"] == 0 and not env.engine.live_enabled


def test_wrong_or_nonofficial_resolution_cannot_release_money(env):
    _, key = placed(env)
    env.engine.apply_report(key, dict(terminal=True, fills=[fill()], originalQuantity="2"))
    snap = deepcopy(env.feed.value)
    snap["labels"] = {
        snap["market"]["marketId"]: dict(
            winner="UP",
            receivedUs=START + 301000000,
            source="binance_close",
            conditionId=snap["market"]["conditionId"],
        )
    }
    with pytest.raises(Rejected):
        env.engine.tick(snap, START + 360000000)
    assert env.store.read()["positions"][key]["status"] == "OPEN"


def test_unknown_freezes_budget_and_prevents_duplicate_send(env):
    env.transport.fail_submit = True
    _, key = placed(env)
    s = env.store.read()
    assert s["orders"][key]["status"] == "UNKNOWN"
    assert s["orders"][key]["reserve"] == "2"
    assert not env.engine.live_enabled
    with pytest.raises(Rejected):
        env.engine.enable("开启真实交易")
    env.engine.tick(env.feed.value, NOW + 1000000)
    drain(env.engine)
    assert env.transport.posts == 1
    assert "DO_NOT_LOG_PRIVATE_KEY" not in canonical(env.store.events()).decode()


def test_recovery_keeps_confirmed_partial_fills_and_never_resends(tmp_path, core):
    store = Store(tmp_path / "recovery")
    feed, transport = SnapshotFeed(), MockTransport()
    engine = Engine(store, core, feed, transport=transport, allow_live=True, clock=lambda: NOW)
    from types import SimpleNamespace

    e = SimpleNamespace(store=store, feed=feed, transport=transport, engine=engine, core=core)
    instance, key = placed(e)
    engine.apply_report(key, dict(terminal=False, fills=[fill()], originalQuantity="5"))
    engine.close()
    store.close()
    restored = Store(tmp_path / "recovery")
    engine2 = Engine(restored, core, feed, transport=transport, allow_live=True, clock=lambda: NOW)
    try:
        s = restored.read()
        assert not engine2.live_enabled and s["orders"][key]["status"] == "UNKNOWN"
        assert s["positions"][key]["quantity"] == "2"
        engine2.apply_report(key, dict(terminal=True, fills=[fill()], originalQuantity="5"))
        assert len(restored.read()["fills"]) == 1
        assert transport.posts == 1
        assert D(restored.read()["instances"][instance]["account"]["cash"]) == D("99.1664")
    finally:
        engine2.close()
        restored.close()


@pytest.mark.parametrize("phase", ["prepare", "venue_reject"])
def test_proven_unsent_or_rejected_intent_releases_budget_without_loss(env, phase):
    env.transport.fail_prepare = phase == "prepare"
    env.transport.reject_submit = phase == "venue_reject"
    instance, key = placed(env)
    s = env.store.read()
    assert s["orders"][key]["status"] == "REJECTED"
    assert s["orders"][key]["reserve"] == "0"
    assert not s["positions"] and s["instances"][instance]["account"]["losses"] == 0
    assert s["instances"][instance]["account"]["step"] == 0


def test_pause_while_signing_prevents_send(env):
    entered, release = threading.Event(), threading.Event()
    original = env.transport.prepare

    def blocked(order):
        entered.set()
        assert release.wait(5)
        return original(order)

    env.transport.prepare = blocked
    activate(env, live=True)
    env.engine.tick(env.feed.value, NOW)
    assert entered.wait(5)
    env.engine.pause()
    release.set()
    drain(env.engine)
    assert env.transport.posts == 0
    assert next(iter(env.store.read()["orders"].values()))["status"] == "REJECTED"


def test_switch_preserves_original_unresolved_order_and_blocks_new_live(env):
    first, key = placed(env)
    s = env.store.read()
    second = env.engine.activate(s["instances"][first]["contentHash"], new_instance=True)
    assert second != first and not env.engine.live_enabled
    assert env.store.read()["orders"][key]["instanceId"] == first
    with pytest.raises(Rejected):
        env.engine.enable("开启真实交易")
    env.engine.apply_report(key, dict(terminal=True, fills=[fill()], originalQuantity="2"))
    assert env.store.read()["positions"][key]["instanceId"] == first


@pytest.mark.parametrize(
    "gate",
    [
        "stale",
        "clock",
        "fee",
        "wallet",
        "balance",
        "allowance",
        "maxOrder",
        "exposure",
        "daily",
        "drawdown",
        "external",
    ],
)
def test_execution_gates_fail_closed(env, gate):
    instance = activate(env)
    env.engine.sync_wallet()
    with env.store.transaction() as s:
        if gate == "wallet":
            s["wallet"]["atUs"] = 0
        if gate == "balance":
            s["wallet"]["balance"] = "0"
        if gate == "allowance":
            s["wallet"]["allowance"] = "0"
        if gate == "maxOrder":
            s["instances"][instance]["config"]["maxOrder"] = "1"
        if gate == "exposure":
            s["instances"][instance]["config"]["maxExposure"] = "1"
        if gate == "external":
            s["wallet"]["externalOrders"] = [dict(remoteId="external")]
        if gate == "daily":
            from datetime import datetime, timezone

            s["daily"][datetime.fromtimestamp(NOW / 1e6, timezone.utc).date().isoformat()] = "-10"
        if gate == "drawdown":
            s["pnl"] = "-20"
    if gate == "stale":
        env.feed.value["books"]["UP"]["sourceUs"] -= 3000000
    if gate == "clock":
        env.feed.value["feed"]["timeSync"]["status"] = "unsynced"
    if gate == "fee":
        env.feed.value["fee"] = None
    with pytest.raises(Rejected):
        env.engine.enable("开启真实交易")
    assert not env.engine.live_enabled and env.transport.posts == 0


def test_runtime_cannot_change_while_orders_are_unresolved(env):
    placed(env)
    env.engine.pause()
    with pytest.raises(Rejected):
        env.engine.configure(dict(baseAmount="3"))


def test_empty_terminal_report_does_not_count_as_loss(env):
    instance, key = placed(env, "martin11")
    env.engine.apply_report(key, dict(terminal=True, fills=[], originalQuantity="5"))
    s = env.store.read()
    assert s["orders"][key]["status"] == "CANCELED"
    assert s["instances"][instance]["account"]["step"] == 0
    assert s["instances"][instance]["account"]["losses"] == 0


def test_over_budget_confirmation_is_recorded_and_halts_new_entries(env):
    _, key = placed(env)
    env.engine.apply_report(key, dict(terminal=True, fills=[fill(quantity="6")], originalQuantity="6"))
    s = env.store.read()
    assert D(s["orders"][key]["confirmedCost"]) > D("2")
    assert s["halted"] and not env.engine.live_enabled
    assert s["positions"][key]["quantity"] == "6"


def test_gap_resets_unheld_chain_but_keeps_open_order_budget(env):
    instance, key = placed(env, "martin11")
    with env.store.transaction() as s:
        s["instances"][instance]["account"].update(
            step=2, window=dict(side="UP", expiresUs=START + 900000000)
        )
    env.engine.tick(env.feed.value, NOW + 11000000)
    s = env.store.read()
    a = s["instances"][instance]["account"]
    assert a["gapPending"] and a["window"] is None
    assert s["orders"][key]["reserve"] == "2" and env.transport.posts == 1


def test_terminal_claim_with_unconfirmed_chain_fill_cannot_release_budget(env):
    _, key = placed(env)
    env.engine.apply_report(key, dict(terminal=True, fills=[fill(status="MINED")], originalQuantity="2"))
    order = env.store.read()["orders"][key]
    assert order["status"] == "ACKNOWLEDGED" and order["reserve"] == "2"


def test_failed_manual_binding_leaves_unknown_id_editable(env):
    env.transport.fail_submit = True
    _, key = placed(env)

    def failed(_):
        raise Rejected("远端Token不匹配")

    env.transport.reconcile = failed
    with pytest.raises(Rejected):
        env.engine.reconcile(key, "0x" + "d" * 64)
    assert env.store.read()["orders"][key]["remoteId"] is None


def test_wallet_query_failure_revokes_previous_balance_snapshot(env):
    activate(env)
    env.engine.sync_wallet()

    def failed():
        raise RuntimeError("credential=DO_NOT_LOG")

    env.transport.wallet = failed
    env.engine.enqueue("wallet")
    drain(env.engine)
    assert env.store.read()["wallet"]["atUs"] == 0
    assert "DO_NOT_LOG" not in canonical(env.store.events()).decode()


def test_confirmed_price_violation_is_recorded_and_halts(env):
    _, key = placed(env)
    f = fill()
    f.update(price=".6", principal="1.2")
    env.engine.apply_report(key, dict(terminal=True, fills=[f], originalQuantity="2"))
    s = env.store.read()
    assert s["positions"][key]["quantity"] == "2" and s["halted"]
    assert not env.engine.live_enabled


def test_signing_cannot_carry_an_intent_past_original_entry_deadline(env):
    from conftest import snapshot

    decision_at = START + 269000000
    send_at = START + 270500000
    env.feed.value = snapshot(now=decision_at)
    env.engine.clock = lambda: decision_at
    env.transport.clock = lambda: decision_at
    activate(env, live=True)
    original = env.transport.prepare

    def delayed(order):
        result = original(order)
        env.feed.value = snapshot(now=send_at)
        env.engine.clock = lambda: send_at
        return result

    env.transport.prepare = delayed
    env.engine.tick(env.feed.value, decision_at)
    drain(env.engine)
    assert env.transport.posts == 0
    order = next(iter(env.store.read()["orders"].values()))
    assert order["status"] == "REJECTED" and "入场时间" in order["reason"]
