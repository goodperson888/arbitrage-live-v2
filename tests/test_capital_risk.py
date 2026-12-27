from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from arbitrage_live_v2 import capital, order_rules, risk
from arbitrage_live_v2.common import Rejected, canonical
from arbitrage_live_v2.engine import Engine
from arbitrage_live_v2.store import Store
from conftest import (
    NOW,
    START,
    MockTransport,
    SnapshotFeed,
    activate,
    bundle,
    drain,
    fill,
    placed,
    snapshot,
    spec_for,
)


def current(env):
    s = env.store.read()
    return s, s["instances"][s["active"]]


def full(env, **overrides):
    c = env.engine.state()["capital"]["suggestedConfig"]
    env.engine.configure(dict(c, **overrides))


@pytest.mark.parametrize("base", ["1", "2.5", ".01"])
def test_exact_eleven_level_table_and_remaining(env, base):
    activate(env, "martin11")
    env.engine.configure(dict(baseAmount=base))
    s, i = current(env)
    b = s["bundles"][i["contentHash"]]
    for k in range(11):
        i["account"]["step"] = k
        p = capital.build_plan(b, i["config"], i["account"])
        assert D(p["nextBudget"]) == D(base) * 2**k
        assert D(p["remainingWorst"]) == D(base) * (2048 - 2**k)
        assert D(p["fullRound"]) == D(base) * 2047
        assert D(p["maxOrder"]) == D(base) * 1024
        assert [D(r["budget"]) for r in p["levels"]] == [D(base) * 2**n for n in range(11)]
    i["account"]["failureStopped"] = True
    p = capital.build_plan(b, i["config"], i["account"])
    assert p["nextBudget"] == "0" and p["currentLevel"] is None


def test_legacy_custom_limits_honestly_stop_at_four_and_never_raise_themselves(env):
    activate(env, "martin11")
    env.engine.configure(dict(baseAmount=None))
    before = env.store.read()
    c = env.engine.state()["capital"]
    assert {v["field"]: v["firstBlockedLevel"] for v in c["plan"]["conflicts"]} == dict(
        allocation=7, maxOrder=5, maxExposure=6, maxDailyLoss=4, maxDrawdown=5
    )
    assert c["plan"]["coveredLevels"] == c["coverageThroughLevel"] == 3
    preview = env.engine.preview_config({})
    assert not preview["saved"] and env.store.read() == before
    with pytest.raises(Rejected, match="限额冲突"):
        env.engine.configure(dict(capitalMode="full"))
    suggested = preview["suggestedConfig"]
    assert suggested["allocation"] == "2047.00" and suggested["maxOrder"] == "1024.00"
    assert suggested["maxDailyLoss"] == suggested["maxDrawdown"] == "2047.00"
    full_preview = env.engine.preview_config(suggested)
    assert full_preview["plan"]["fullCompatible"] and full_preview["coverageThroughLevel"] == 11
    assert env.store.read() == before and not env.engine.live_enabled
    env.engine.configure(suggested)
    assert env.engine.state()["capital"]["plan"]["fullCompatible"]
    assert not env.engine.live_enabled


def test_seven_lost_next_eight_is_fifteen_and_signing_rechecks(env):
    key = activate(env, "martin11", live=True)
    with env.store.transaction() as s:
        s["pnl"] = "-7"
        s["daily"][risk.project(s, s["instances"][key], NOW, "0")["dayUtc"]] = "-7"
        a = s["instances"][key]["account"]
        a.update(step=2, cycleTrades=2, cyclePnl="-3", cash="93")
    # Budget 8 (base 2, step 2) is rejected before signing at the normal gate.
    s, i = current(env)
    p = risk.project(s, i, NOW, "8")
    assert p["projectedDailyLoss"] == "15" and not p["allowed"]
    assert any(v["field"] == "maxDailyLoss" for v in p["issues"])
    assert any("15" in v for v in env.engine._gates(s, i, env.feed.value, NOW, budget=D(8)))
    with env.store.transaction() as s:
        s["instances"][key]["account"]["step"] = 0
        s["daily"] = {}
        s["pnl"] = "0"
    # Register with 0 loss; change risk before the worker enters signing.
    env.engine.enqueue = lambda *_: None
    env.engine.tick(env.feed.value, NOW)
    s, i = current(env)
    order = next(iter(s["orders"]))
    with env.store.transaction() as s:
        day = risk.project(s, s["instances"][key], NOW, "0")["dayUtc"]
        s["daily"][day] = "-9"
    env.engine._submit(order)
    assert env.transport.prepares == env.transport.posts == 0
    assert env.store.read()["orders"][order]["status"] == "REJECTED"
    assert env.store.read()["orders"][order]["reserve"] == "0"


def test_same_projection_rechecks_after_signing(env):
    activate(env, "martin11", live=True)
    original = env.transport.prepare

    def prepare(order):
        result = original(order)
        with env.store.transaction() as s:
            day = risk.project(s, s["instances"][s["active"]], NOW, "0")["dayUtc"]
            s["daily"][day] = "-9"
        return result

    env.transport.prepare = prepare
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    s, _ = current(env)
    assert env.transport.prepares == 1 and env.transport.posts == 0
    assert next(iter(s["orders"].values()))["status"] == "REJECTED"
    assert any(e["type"] == "SEND_GATE_REJECTED" for e in env.store.events())


def test_partial_held_plus_reserve_and_other_instance_are_counted_once(env):
    instance, order = placed(env)
    env.engine.apply_report(order, dict(terminal=False, fills=[fill()], originalQuantity="5"))
    s, i = current(env)
    p = risk.project(s, i, NOW, "2", order_id=order)
    assert D(p["positionRisk"]) == D(".8336")
    assert D(p["reserve"]) == D("1.1664")
    assert D(p["projectedExposure"]) == 2 and D(p["incrementalRisk"]) == 0
    assert D(p["instanceAvailable"]) == D("99.1664")
    s["orders"]["elsewhere"] = dict(id="elsewhere", instanceId="other", status="UNKNOWN", reserve="3")
    p = risk.project(s, i, NOW, "2", order_id=order)
    assert D(p["projectedExposure"]) == 5
    assert D(p["projectedDailyLoss"]) == 5
    assert instance == i["id"]


def test_multiple_rounds_day_rollover_keeps_step_and_open_risk(env):
    instance = activate(env, "martin11")
    with env.store.transaction() as s:
        a = s["instances"][instance]["account"]
        a.update(step=3, cycleTrades=3, cyclePnl="-7", cycleInvested="7")
        s["pnl"], s["peakEquity"] = "-12", "4"
        day = risk.project(s, s["instances"][instance], NOW, "0")["dayUtc"]
        s["daily"][day] = "-7"
        s["orders"]["frozen"] = dict(status="UNKNOWN", reserve="2", instanceId="old")
    s, i = current(env)
    before = risk.project(s, i, NOW, "8")
    after = risk.project(s, i, NOW + 86400000000, "8")
    assert D(before["projectedDailyLoss"]) == 17
    assert D(after["projectedDailyLoss"]) == 10
    assert D(after["projectedDrawdown"]) == 26
    assert after["dayStartBeijing"][11:16] == "08:00"
    assert i["account"]["step"] == 3 and i["account"]["cyclePnl"] == "-7"


def test_restore_and_explicit_new_keep_global_losses_pending_and_config(env):
    instance = activate(env, "martin11")
    with env.store.transaction() as s:
        a = s["instances"][instance]["account"]
        a.update(step=3, cash="93", cyclePnl="-7", cycleTrades=3, cycleInvested="7")
        s["pnl"] = "-7"
        day = risk.project(s, s["instances"][instance], NOW, "0")["dayUtc"]
        s["daily"][day] = "-7"
    s, i = current(env)
    old_cycle = i["account"]["cycleId"]
    assert env.engine.activate(i["contentHash"]) == instance
    assert current(env)[1]["account"]["step"] == 3
    with pytest.raises(Rejected, match="未完成轮次"):
        env.engine.configure(dict(baseAmount="3"))
    second = env.engine.activate(i["contentHash"], new_instance=True)
    s, j = current(env)
    assert second != instance and j["account"]["step"] == 0 and j["account"]["cash"] == "93"
    assert s["instances"][instance]["account"]["cycleId"] == old_cycle
    env.engine.configure(dict(maxDailyLoss="8"))
    env.engine.activate(i["contentHash"], instance_id=instance)
    s, i = current(env)
    assert i["config"]["maxDailyLoss"] == "8" and i["account"]["step"] == 3
    p = risk.project(s, i, NOW, "8")
    assert not p["allowed"] and p["projectedDailyLoss"] == "15"
    assert not env.engine.live_enabled


def test_restart_and_gap_false_preserve_unfinished_round(tmp_path, core):
    directory = tmp_path / "restart"
    store = Store(directory)
    feed, transport = SnapshotFeed(), MockTransport()
    engine = Engine(store, core, feed, transport=transport, clock=lambda: NOW)
    b = bundle(core, spec_for(gapReset=False), sizing="martin11")
    engine.import_bundle(canonical(b))
    key = engine.activate(b["contentHash"])
    with store.transaction() as s:
        a = s["instances"][key]["account"]
        a.update(step=3, cash="93", cyclePnl="-7", cycleInvested="7", cycleTrades=3)
        cycle = a["cycleId"]
        engine._gap(s, NOW)
    engine.pause()
    engine.close()
    store.close()
    store2 = Store(directory)
    engine2 = Engine(store2, core, feed, transport=transport, clock=lambda: NOW)
    try:
        a = store2.read()["instances"][key]["account"]
        assert (a["step"], a["cyclePnl"], a["cycleInvested"], a["cycleId"]) == (3, "-7", "7", cycle)
        assert not engine2.live_enabled and store2.read()["wallet"]["atUs"] == 0
    finally:
        engine2.close()
        store2.close()


def test_theoretical_one_dollar_probe_is_separate_from_real_minimum(env):
    key = activate(env, "martin11")
    env.engine.configure(dict(baseAmount="3"))
    for b in env.feed.value["books"].values():
        b["minOrderSize"] = "5"
    env.engine.sync_wallet()
    env.engine.enable("开启真实交易")
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    s, _ = current(env)
    assert s["probes"] and env.transport.posts == 1
    assert next(iter(s["orders"].values()))["budget"] == "3"
    assert key == s["active"]


def test_fee_inclusive_one_dollar_can_be_rejected_without_raising_budget(env):
    activate(env, "martin11")
    env.engine.configure(dict(baseAmount=None, minOrderPolicy="strict"))
    env.engine.sync_wallet()
    env.engine.enable("开启真实交易")
    # Constraints can change after enabling; the exact same preflight must run
    # again without contaminating the core's theoretical 1U probe.
    for b in env.feed.value["books"].values():
        b["minOrderSize"] = "2"
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    s, i = current(env)
    assert s["probes"] and not s["orders"] and env.transport.posts == 0
    assert i["account"]["step"] == 0 and i["account"]["cycleTrades"] == 0
    assert "小于CLOB最小" in i["reason"]
    assert env.engine.state()["capital"]["plan"]["baseAmount"] == "1"


@pytest.mark.parametrize(
    "tick,cap",
    [
        (".1", ".5"),
        (".01", ".43"),
        (".005", ".435"),
        (".0025", ".4325"),
        (".001", ".433"),
        (".0001", ".4333"),
    ],
)
def test_fak_encoding_matches_pinned_sdk_pure_functions(tick, cap):
    from polymarket._internal.actions.orders.market import (
        _compute_market_order_amounts,
        adjust_buy_amount_for_fees,
    )
    from polymarket._internal.actions.orders.market_data import PlatformFeeInfo

    rules = dict(tickSize=tick, minShares=".01", rate=".07", exponent="1")
    for budget in ("1", "2.77", "1024"):
        quote = dict(principal=str(D(budget) / D("1.042")))
        c = order_rules.check(budget, cap, quote, rules)
        amount = D(quote["principal"]).quantize(D(".01"), rounding="ROUND_FLOOR")
        adjusted = adjust_buy_amount_for_fees(
            amount=amount,
            max_spend=D(budget),
            price=D(cap),
            fee=PlatformFeeInfo(rate=D(".07"), exponent=D(1)),
        )
        maker, taker = _compute_market_order_amounts(
            side="BUY", amount=adjusted, price=D(cap), tick_size=D(tick)
        )
        assert (str(maker), str(taker)) == (c["makerAmount"], c["takerAmount"])
        order_rules.check(budget, cap, quote, rules, encoded=(maker, taker))
        with pytest.raises(Rejected, match="不一致"):
            order_rules.check(budget, cap, quote, rules, encoded=(maker + 1, taker))


def test_order_metadata_missing_tick_off_grid_and_units_do_not_mix():
    fee = dict(tickSize=".01", rate=".07", exponent="1", minOrderSize="5")
    with pytest.raises(Rejected, match="等待CLOB"):
        order_rules.constraints(fee, {})
    rules = order_rules.constraints(fee, dict(minOrderSize="1"))
    with pytest.raises(Rejected, match="整数倍"):
        order_rules.check("2", ".435", dict(principal="1.91"), rules)


def test_negative_win_round_evidence_and_unredeemed_cash_stays_gated(env):
    instance, order = placed(env, "martin11")
    env.engine.apply_report(order, dict(terminal=True, fills=[fill()], originalQuantity="2"))
    with env.store.transaction() as s:
        a = s["instances"][instance]["account"]
        a.update(step=3, cyclePnl="-7", cycleTrades=3, cycleInvested="7.8336")
        cycle = a["cycleId"]
        s["pnl"] = "-7"
    labels = {
        env.feed.value["market"]["marketId"]: dict(
            winner="UP",
            receivedUs=START + 301000000,
            source="CLOB tokens.winner",
            conditionId=env.feed.value["market"]["conditionId"],
        )
    }
    with env.store.transaction() as s:
        env.engine._settle(s, labels, START + 360000000)
    s, i = current(env)
    assert i["account"]["step"] == 0 and i["account"]["cyclePnl"] == "0"
    assert D(i["account"]["completedPnl"]) == D("-5.8336")
    assert i["account"]["negativeWinCycles"] == 1
    assert s["cycles"][cycle]["negativeWin"] and s["cycles"][cycle]["invested"] == "7.8336"
    assert s["payoutReceivable"] == "2" and s["wallet"]["atUs"] == 0
    p = risk.project(s, i, NOW, "2")
    assert p["receivable"] == "2"
    with env.store.transaction() as s:
        s["wallet"].update(balance="0", allowance="1000", atUs=NOW)
    with pytest.raises(Rejected, match="可用资金"):
        env.engine.enable("开启真实交易")


def test_legacy_migration_scans_all_history_and_preserves_audit(tmp_path, core):
    directory = tmp_path / "migration"
    store = Store(directory)
    feed, transport = SnapshotFeed(), MockTransport()
    engine = Engine(store, core, feed, transport=transport, clock=lambda: NOW)
    e = SimpleNamespace(store=store, engine=engine, feed=feed, transport=transport, core=core)
    instance = activate(e, "martin11")
    engine.close()
    with store.transaction() as s:
        s.pop("accountingVersion")
        a = s["instances"][instance]["account"]
        for field in ("cycleId", "cycleInvested", "cycleFees"):
            a.pop(field)
        a.update(step=2, cycleTrades=2, cyclePnl="-3")
        for n in range(205):
            s["positions"][f"old-{n}"] = dict(
                id=f"old-{n}",
                instanceId=instance,
                status="RESOLVED",
                cost="1",
                fee=".01",
                payout="2",
                createdUs=n,
            )
        store.event("OLD_WITNESS", preserved="evidence")
    old_events = store.db.execute("SELECT * FROM events").fetchall()
    store.close()
    store2 = Store(directory)
    engine2 = Engine(store2, core, feed, transport=transport, clock=lambda: NOW)
    try:
        s = store2.read()
        assert s["payoutReceivable"] == "410"
        a = s["instances"][instance]["account"]
        assert (a["cycleInvested"], a["cycleFees"], a["step"]) == ("2", "0.02", 2)
        assert (
            store2.db.execute("SELECT * FROM events WHERE seq<=?", (len(old_events),)).fetchall()
            == old_events
        )
        assert store2.db.execute("SELECT count(*) FROM entities WHERE kind='positions'").fetchone()[0] == 205
        store2.verify_events()
    finally:
        engine2.close()
        store2.close()


def test_target_t073_full_eleven_losses_stop_and_never_send_twelfth(env):
    spec = spec_for("A5", id="T073_A5_NONE", name="T073/A5 ATR距离≥1.0", gapReset=False, lagMs=0)
    b = bundle(env.core, spec, sizing="martin11")
    env.engine.import_bundle(canonical(b))
    env.engine.activate(b["contentHash"])
    full(env)
    for n in range(11):
        start = START + n * 300000000
        now = start + 122000000
        env.engine.clock = lambda: now
        env.transport.clock = lambda: now
        snap = snapshot(spec, now)
        snap["market"].update(marketId=f"market-{n}", startUs=start, endUs=start + 300000000)
        snap["feed"]["opens"][str(start)] = dict(price=100, receivedUs=start)
        for book in snap["books"].values():
            book["asks"] = [[".4", "100000"]]
        env.feed.value = snap
        env.engine.sync_wallet()
        # Mock wallet must cover the selected local plan; no real client exists.
        with env.store.transaction() as s:
            s["wallet"].update(balance="10000", allowance="10000")
        if n == 0:
            env.engine.enable("开启真实交易")
        env.engine.tick(snap, now)
        drain(env.engine)
        s, a = current(env)
        assert len(s["orders"]) == n + 1, (n, a["reason"])
        order = list(s["orders"])[-1]
        assert D(s["orders"][order]["budget"]) == 2**n
        # All-in actual cost equals budget (fees already included).
        qty = (D(2) ** n / D(".4168")).quantize(D(".000001"), rounding="ROUND_FLOOR")
        env.engine.apply_report(
            order, dict(terminal=True, fills=[fill(f"trade-{n}", str(qty))], originalQuantity=str(qty))
        )
        labels = {
            f"market-{n}": dict(
                winner="DOWN",
                receivedUs=start + 301000000,
                source="CLOB tokens.winner",
                conditionId=snap["market"]["conditionId"],
            )
        }
        with env.store.transaction() as s:
            env.engine._settle(s, labels, start + 360000000)
        assert current(env)[1]["account"]["failureStopped"] == (n == 10)
    s, i = current(env)
    assert env.transport.posts == 11 and not env.engine.live_enabled
    assert i["account"]["failureStopped"] and i["account"]["capLossCycles"] == 1
    assert env.engine.state()["capital"]["plan"]["nextBudget"] == "0"
    env.engine.activate(b["contentHash"])
    with pytest.raises(Rejected, match="失败"):
        env.engine.enable("开启真实交易")
    assert env.transport.posts == 11


def test_fixed_stays_single_budget_plan(env):
    activate(env, "fixed")
    c = env.engine.state()["capital"]
    assert c["plan"]["maxLevels"] == 1 and c["plan"]["fullRound"] == "2"
    assert c["plan"]["nextBudget"] == "2" and c["plan"]["remainingWorst"] == "2"


def test_funding_stop_keeps_round_instead_of_booking_a_finished_stop(env):
    instance = activate(env, "martin11", live=True)
    with env.store.transaction() as s:
        a = s["instances"][instance]["account"]
        a.update(cash="3", step=3, cyclePnl="-7", cycleTrades=3, cycleInvested="7")
        cycle = a["cycleId"]
    env.engine.tick(env.feed.value, NOW)
    a = current(env)[1]["account"]
    assert a["stopped"] and not env.engine.live_enabled
    assert (a["step"], a["cyclePnl"], a["cycleTrades"], a["cycleId"]) == (3, "-7", 3, cycle)
    assert not env.store.read()["cycles"] and a["stopPnl"] == "0"


def test_rest_book_constraints_survive_stream_updates_and_tick_changes(env):
    from arbitrage_live_v2.marketdata import Feed

    feed = Feed(env.core, env.store)
    feed.market = snapshot()["market"]
    feed.book_event(
        dict(
            event_type="book",
            asset_id="10001",
            timestamp=NOW // 1000,
            min_order_size="5",
            tick_size=".01",
            asks=[dict(price=".4", size="10")],
        ),
        NOW,
    )
    feed.book_event(
        dict(
            event_type="book",
            asset_id="10001",
            timestamp=NOW // 1000 + 1000,
            asks=[dict(price=".41", size="11")],
        ),
        NOW + 1000000,
    )
    assert feed.books["UP"]["minOrderSize"] == "5" and feed.books["UP"]["tickSize"] == ".01"
    feed.book_event(
        dict(
            event_type="tick_size_change",
            asset_id="10001",
            timestamp=NOW // 1000 + 2000,
            new_tick_size=".001",
        ),
        NOW + 2000000,
    )
    assert feed.books["UP"]["tickSize"] == "0.001"
    assert feed.books["UP"]["sourceUs"] == NOW + 1000000  # Tick update never refreshes asks.
    feed.book_event(
        dict(event_type="tick_size_change", asset_id="10001", timestamp=NOW // 1000, new_tick_size=".1"),
        NOW + 3000000,
    )
    assert feed.books["UP"]["tickSize"] == "0.001"


def test_constraints_changing_during_signing_prevent_send(env):
    activate(env, live=True)
    original = env.transport.prepare

    def prepare(order):
        result = original(order)
        env.feed.value["books"]["UP"]["minOrderSize"] = "100"
        return result

    env.transport.prepare = prepare
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    order = next(iter(env.store.read()["orders"].values()))
    assert env.transport.prepares == 1 and env.transport.posts == 0
    assert order["status"] == "REJECTED" and "最小订单" in order["reason"]


def test_strict_core_cap_is_rounded_down_for_venue_without_changing_probe(env):
    spec = spec_for(strictCap=True)
    b = bundle(env.core, spec, sizing="martin11")
    env.engine.import_bundle(canonical(b))
    env.engine.activate(b["contentHash"])
    env.engine.configure(dict(baseAmount="3"))
    for book in env.feed.value["books"].values():
        book["minOrderSize"] = "5"
    env.engine.sync_wallet()
    env.engine.enable("开启真实交易")
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    s, _ = current(env)
    order = next(iter(s["orders"].values()))
    assert order["strategyCap"] == "0.499999999999999999"
    assert D(order["cap"]) == D(".49")
    assert env.transport.posts == 1 and s["probes"]
    assert s["bundles"][b["contentHash"]]["strategy"]["definition"]["strictCap"] is True


def test_observe_execution_preview_does_not_mutate_theoretical_probe(env):
    activate(env, "martin11")
    env.engine.configure(dict(baseAmount=None, minOrderPolicy="strict"))
    for book in env.feed.value["books"].values():
        book["minOrderSize"] = "5"
    before = env.store.read()
    c = env.engine.state()["capital"]
    assert not c["projection"]["walletFresh"]
    assert all(not x["allowed"] and "小于CLOB最小" in x["message"] for x in c["executionPreview"])
    assert env.store.read() == before and not env.transport.posts


def test_preview_and_gate_use_stricter_global_limits_even_for_legacy_instance(env):
    activate(env, "martin11")
    s, i = current(env)
    s["config"]["maxOrder"] = "1"
    b = s["bundles"][i["contentHash"]]
    result = risk.report(s, i, b, NOW)
    assert result["plan"]["firstBlockedLevel"] == 1
    assert result["coverageThroughLevel"] == 0
    assert any(v["field"] == "maxOrder" for v in result["projection"]["issues"])
    assert i["config"]["maxOrder"] == "10"


def test_impossible_full_plan_does_not_offer_an_out_of_range_savable_suggestion(env):
    activate(env, "martin11")
    env.engine.configure(dict(baseAmount="1000"))
    c = env.engine.state()["capital"]
    assert not c["suggestionAvailable"] and "100万" in c["suggestionUnavailableReason"]
    assert not c["plan"]["fullCompatible"]
    assert not env.engine.live_enabled


def test_full_recommendation_does_not_count_current_round_loss_or_pending_twice(env):
    instance = activate(env, "martin11")
    env.engine.configure(dict(baseAmount=None))
    with env.store.transaction() as s:
        a = s["instances"][instance]["account"]
        a.update(step=3, cyclePnl="-7", cycleTrades=3, cycleInvested="7", cash="93")
        s["pnl"] = "-7"
        day = risk.project(s, s["instances"][instance], NOW, "0")["dayUtc"]
        s["daily"][day] = "-7"
    c = env.engine.state()["capital"]
    assert c["suggestedConfig"]["allocation"] == "2047.00"
    assert c["suggestedConfig"]["maxDailyLoss"] == "2047.00"
    with env.store.transaction() as s:
        a = s["instances"][instance]["account"]
        a["pending"] = dict(orderId="own")
        s["orders"]["own"] = dict(id="own", instanceId=instance, status="UNKNOWN", reserve="8")
    c = env.engine.state()["capital"]
    assert c["suggestedConfig"]["allocation"] == "2047.00"
    assert c["suggestedConfig"]["maxExposure"] == "1024.00"
    assert c["suggestedConfig"]["maxDailyLoss"] == "2047.00"
