"""All ledgers/feeds are synthetic; socket access is forbidden for this audit."""

from copy import deepcopy
from decimal import Decimal as D

import pytest

from arbitrage_live_v2 import amounts, capital, order_rules, risk
from arbitrage_live_v2.common import Rejected, canonical
from conftest import NOW, START, bundle, drain, fill, snapshot, spec_for
from test_execution_options import advance, settle_jobs
from test_fok_step_audit import audit_env as audit_env, crash_restart, fail_once, no_network as no_network, unchanged

FEE = dict(rate=".07", exponent="1", tickSize=".01", atUs=NOW)
PRINCIPAL = dict(amountMode="principal")


def start(e, step=0, sizing="martin11", mode="A5", **changes):
    spec = spec_for(mode, gapReset=False, lagMs=0)
    b = bundle(e.core, spec, sizing=sizing)
    e.engine.import_bundle(canonical(b))
    key = e.engine.activate(b["contentHash"])
    settings = dict(allocation="10000", maxOrder="2000", maxExposure="5000",
                    maxDailyLoss="10000", maxDrawdown="10000", baseAmount="1",
                    amountMode="principal", minOrderPolicy="venue", depthHeadroomEnabled=False)
    settings.update(changes)
    e.engine.configure(settings)
    e.feed.value = snapshot(spec, now=e.now)
    with e.store.transaction() as s:
        # A known principal-mode historical cycle fixture, never a user migration.
        a = s["instances"][key]["account"]
        a.update(step=step, cycleTrades=step, cycleInvested=str(2**step - 1), cyclePnl=str(1-2**step))
    e.engine.sync_wallet()
    e.engine.enable("开启真实交易")  # MockTransport only.
    return key, deepcopy(e.store.read()["instances"][key]["account"])


@pytest.mark.parametrize("tick,cap", [(".1", ".5"), (".01", ".43"), (".005", ".435"),
                                    (".0025", ".4325"), (".001", ".433"), (".0001", ".4333")])
@pytest.mark.parametrize("amount", ["1", "2.77", "1024"])
def test_principal_matches_pinned_sdk_and_never_deducts_fees(tick, cap, amount):
    from polymarket._internal.actions.orders.market import _compute_market_order_amounts, adjust_buy_amount_for_fees
    from polymarket._internal.actions.orders.market_data import PlatformFeeInfo

    fee = dict(FEE, tickSize=tick)
    q = amounts.quote([[".4", "100000"]], amount, cap, fee, PRINCIPAL)
    rules = order_rules.constraints(fee, dict(minOrderSize=".01"), PRINCIPAL)
    result = order_rules.check(q["budget"], cap, q, rules)
    adjusted = adjust_buy_amount_for_fees(amount=D(amount), price=D(cap), max_spend=D(q["budget"]),
                                         fee=PlatformFeeInfo(rate=D(".07"), exponent=D(1)))
    assert adjusted == D(amount)
    maker, taker = _compute_market_order_amounts(amount=adjusted, price=D(cap), side="BUY", tick_size=D(tick))
    assert (str(maker), str(taker)) == (result["makerAmount"], result["takerAmount"])
    order_rules.check(q["budget"], cap, q, rules, encoded=(maker, taker))
    assert D(result["principal"]) == D(amount) and not result["feeIncluded"]
    assert D(q["quantity"]) == D(taker) / 1000000
    assert D(q["budget"]) == D(amount) + D(q["feeReserve"]) > D(amount)
    assert D(q["cost"]) <= D(q["budget"])


@pytest.mark.parametrize("base", ["1", "2.5", ".01", "1.009"])
def test_eleven_rung_plan_separates_principal_fees_and_remaining(core, base):
    b = bundle(core, sizing="martin11")
    cfg = dict(allocation="1000000", maxOrder="1000000", maxExposure="1000000",
               maxDailyLoss="1000000", maxDrawdown="1000000", baseAmount=base, **PRINCIPAL)
    for k in range(11):
        p = capital.build_plan(b, cfg, dict(step=k), fee=FEE, cap=".5")
        assert D(p["principalRound"]) == sum((D(base)*2**i).quantize(D(".01"), rounding="ROUND_FLOOR") for i in range(11))
        assert [D(r["nominalAmount"]) for r in p["levels"]] == [D(base)*2**i for i in range(11)]
        assert D(p["fullRound"]) == D(p["principalRound"]) + D(p["feeReserveRound"])
        assert D(p["remainingWorst"]) == sum(D(r["budget"]) for r in p["levels"][k:])
        assert D(p["nextBudget"]) == D(p["levels"][k]["budget"])
        assert p["fullCompatible"] and not p["feeIncluded"]
    unknown = capital.build_plan(b, cfg)
    assert not unknown["fullCompatible"] and not unknown["amountsReady"] and unknown["coveredLevels"] == 0


@pytest.mark.parametrize("mode", ["A5", "window", "engulfing"])
@pytest.mark.parametrize("step", [0, 3, 10])
def test_every_rung_and_strategy_uses_unchanged_core_probe_and_extra_fee(audit_env, mode, step):
    e = audit_env
    key, before = start(e, step=step, mode=mode)
    core_quote = e.core.runtime.decide
    calls = []

    def wrapped(*args, **kwargs):
        callback = kwargs["quote_budget"]
        def capture(levels, budget, cap):
            q = callback(levels, budget, cap)
            calls.append((D(budget), deepcopy(q)))
            return q
        kwargs["quote_budget"] = capture
        return core_quote(*args, **kwargs)
    e.core.decide = wrapped
    fail_once(e, "fok_zero")
    settle_jobs(e)
    s, _ = unchanged(e, key, before)
    o = next(iter(s["orders"].values()))
    assert e.transport.posts == 1 and o["status"] == "REJECTED"
    assert [c[0] for c in calls] == [D(1), D(2)**step]
    assert calls[0][1].get("amountMode") is None  # Theoretical 1U stays fee-inclusive.
    assert calls[1][1]["amountMode"] == "principal"
    assert D(o["execution"]["principal"]) == D(2)**step
    assert D(o["budget"]) > D(o["nominalAmount"]) == D(2)**step
    assert o["comparisonEvidence"]["amountMode"] == "principal"


def test_exact_encoded_shares_can_cross_levels_without_buying_fee_reserve(audit_env):
    e = audit_env
    start(e, sizing="fixed")
    # Two signed shares at .5. Original theoretical 1U also has enough depth,
    # but a naive additional full-total-budget quote would ask for too many.
    for b in e.feed.value["books"].values():
            b["asks"] = [[".4", "1"], [".5", "1.15"]]
    fail_once(e, "fok_zero")
    o = next(iter(e.store.read()["orders"].values()))
    assert o["quote"]["quantity"] == "2.0000"
    assert D(o["quote"]["expectedPrincipal"]) == D(".9")
    assert o["execution"]["principal"] == "1.00" and e.transport.posts == 1


def test_fee_reserve_uses_peak_below_high_cap_and_explicit_zero_rate():
    p = amounts.plan("1024", ".9", FEE)
    assert D(p["feeReserve"]) >= D(p["shares"]) * D(".07") * D(".25")
    zero = amounts.plan("1", ".5", dict(FEE, rate="0"))
    assert zero["budget"] == "1.00" and zero["feeReserve"] == "0"


def test_fee_total_is_checked_before_sign_and_again_before_send(audit_env):
    e = audit_env
    key, _ = start(e)
    e.engine.pause()
    e.engine.configure(dict(maxOrder="1"))
    s = e.engine.state()
    check = next(c for c in s["readiness"]["checks"] if c["id"] == "risk")
    assert not check["passed"] and "1.08" in check["message"]
    e.engine.configure(dict(maxOrder="2000"))
    e.engine.enable("开启真实交易")
    e.engine.enqueue = lambda *_: None
    e.engine.tick(e.feed.value, e.now)
    o = next(iter(e.store.read()["orders"].values()))
    def tighten(_):
        e.transport.prepares += 1
        with e.store.transaction() as s:
            # Simulate another same-account loss while signing.
            day = risk.project(s, s["instances"][key], e.now, "0")["dayUtc"]
            s["daily"][day] = "-9999"
        return dict(fingerprint="mock")
    e.transport.prepare = tighten
    e.engine._submit(o["id"])
    saved = e.store.read()["orders"][o["id"]]
    assert e.transport.prepares == 1 and e.transport.posts == 0
    assert saved["status"] == "REJECTED" and saved["reserve"] == "0"


def test_next_eight_plus_fee_cannot_cross_daily_hard_limit(audit_env):
    e = audit_env
    key, _ = start(e, step=3, maxDailyLoss="15")
    with e.store.transaction() as s:
        day = risk.project(s, s["instances"][key], e.now, "0")["dayUtc"]
        s["daily"][day] = "-7"
    c = e.engine.state()["capital"]
    assert c["plan"]["nextAmount"] == "8" and c["plan"]["nextBudget"] == "8.57"
    assert c["projection"]["projectedDailyLoss"] == "15.57"
    assert any(v["field"] == "maxDailyLoss" for v in c["projection"]["issues"])
    e.engine.tick(e.feed.value, e.now)
    drain(e.engine)
    assert e.transport.prepares == e.transport.posts == 0


@pytest.mark.parametrize("minimum_policy", ["strict", "venue"])
def test_one_dollar_probe_is_not_confused_with_actual_minimum_shares(audit_env, minimum_policy):
    e = audit_env
    key, before = start(e, minOrderPolicy=minimum_policy)
    for book in e.feed.value["books"].values():
        book["minOrderSize"] = "5"
    e.transport.reject_submit = True
    e.engine.tick(e.feed.value, e.now)
    settle_jobs(e)
    s, a = unchanged(e, key, before)
    assert s["probes"] and a["attempted"] == ["fixture-market|UP"]
    assert e.transport.posts == (minimum_policy == "venue")
    if minimum_policy == "venue":
        order = next(iter(s["orders"].values()))
        assert order["execution"]["principal"] == "1.00" and order["execution"]["minimumWarnings"]
    else:
        assert not s["orders"] and "小于CLOB最小" in s["instances"][key]["reason"]


def test_insufficient_real_balance_cannot_spend_fee_or_receivable(audit_env):
    e = audit_env
    start(e)
    with e.store.transaction() as s:
        s["wallet"].update(balance="1", allowance="10000", atUs=e.now)
    check = next(c for c in e.engine.state()["readiness"]["checks"] if c["id"] == "risk")
    assert not check["passed"]
    e.engine.tick(e.feed.value, e.now)
    settle_jobs(e)
    assert e.transport.prepares == e.transport.posts == 0


def test_retry_reuses_nominal_and_never_adds_fees_twice(audit_env):
    e = audit_env
    key, before = start(e, fokRetryEnabled=True)
    fail_once(e, "fok_zero")
    settle_jobs(e)
    advance(e)
    advance(e)
    s, _ = unchanged(e, key, before)
    orders = list(s["orders"].values())
    assert len(orders) == e.transport.posts == 3
    assert {o["nominalAmount"] for o in orders} == {"1"}
    assert {o["budget"] for o in orders} == {"1.08"}
    assert {o["execution"]["principal"] for o in orders} == {"1.00"}


def test_unknown_restart_preserves_total_freeze_and_step(audit_env):
    e = audit_env
    key, before = start(e, step=3)
    order_id = fail_once(e, "timeout")
    saved = e.store.read()["orders"][order_id]
    assert saved["status"] == "UNKNOWN" and D(saved["reserve"]) > 8
    crash_restart(e)
    s, _ = unchanged(e, key, before)
    assert s["orders"][order_id]["reserve"] == saved["reserve"]
    assert not e.engine.live_enabled and e.transport.posts == 1


def test_unknown_fee_change_displays_committed_risk_without_double_count(audit_env):
    e = audit_env
    start(e)
    order_id = fail_once(e, "timeout")
    e.feed.value["fee"]["rate"] = ".14"
    c = e.engine.state()["capital"]
    assert c["plan"]["nextBudget"] == "1.15"
    assert c["projection"]["candidateBudget"] == "1.08"
    assert c["projection"]["incrementalRisk"] == "0"
    assert c["projection"]["exposure"] == e.store.read()["orders"][order_id]["reserve"] == "1.08"


def test_entry_report_preserves_amount_meaning_and_sanitized_fee_numbers(audit_env):
    from arbitrage_live_v2.entry_audit import public_report
    e = audit_env
    start(e)
    fail_once(e, "fok_zero")
    report = public_report(e.store)
    decision = report["decisions"][0]
    assert decision["amountMode"] == "principal" and not decision["feeIncluded"]
    assert decision["budget"] == "1" and decision["budgetMeaning"] == "strategy_rung"
    candidate = decision["preflight"][0]
    assert candidate["nominalAmount"] == "1" and candidate["principal"] == "1.00"
    assert candidate["budget"] == "1.08" and candidate["feeReserve"] == "0.08"
    assert not any(key in canonical(report).decode() for key in ("instanceId", "orderId", "PRIVATE_KEY"))


def test_partial_is_actual_cost_once_and_zero_never_consumes_level(audit_env):
    e = audit_env
    key, _ = start(e)
    e.engine.tick(e.feed.value, e.now)
    drain(e.engine)
    order_id = next(iter(e.store.read()["orders"]))
    f = fill(quantity="1")
    # A partial response freezes the remainder; confirmation is idempotent.
    e.transport.report = dict(terminal=False, fills=[f], originalQuantity="2")
    e.engine._reconcile(order_id)
    e.engine._reconcile(order_id)
    s = e.store.read()
    o, a = s["orders"][order_id], s["instances"][key]["account"]
    cost = D(f["price"]) * D(f["quantity"]) + D(f["fee"])
    assert D(o["confirmedCost"]) == cost and D(o["reserve"]) == D(o["budget"]) - cost
    assert D(a["cycleInvested"]) == cost and D(a["cycleFees"]) == D(f["fee"])
    assert a["step"] == 0 and not a["cycleTrades"] and len(s["fills"]) == 1


def test_config_review_legacy_and_unfinished_cycle_safety(audit_env):
    e = audit_env
    key, _ = start(e)
    e.engine.pause()
    before = e.store.read()
    p = e.engine.preview_config(dict(amountMode="total"))
    assert p["plan"]["amountMode"] == "total" and e.store.read() == before
    with e.store.transaction() as s:
        s["instances"][key]["account"].update(step=1, cycleTrades=1, cycleInvested="1.03")
    with pytest.raises(Rejected, match="未完成轮次不能改变本金/含费口径"):
        e.engine.configure(dict(amountMode="total"))
    with pytest.raises(Rejected, match="未知订单金额口径"):
        e.engine.preview_config(dict(amountMode="bad"))
    e.engine.activate(before["instances"][key]["contentHash"])
    assert e.store.read()["instances"][key]["account"]["step"] == 1


def test_old_configuration_migrates_to_total_without_rewriting_orders(audit_env):
    e = audit_env
    key, _ = start(e)
    order_id = fail_once(e, "timeout")
    # Emulate an old TOTAL order and missing amount fields in an isolated DB.
    with e.store.transaction() as s:
        for cfg in [s["config"], s["instances"][key]["config"]]:
            cfg.pop("amountMode")
            cfg.pop("amountPolicyVersion")
        old_order = deepcopy(s["orders"][order_id])
    crash_restart(e)
    s = e.store.read()
    assert s["config"]["amountMode"] == s["instances"][key]["config"]["amountMode"] == "total"
    assert s["orders"][order_id] == old_order
    assert not e.engine.live_enabled


def test_full_plan_requires_fee_reserve_and_fresh_metadata(audit_env):
    e = audit_env
    start(e)
    e.engine.pause()
    before = e.store.read()
    p = e.engine.preview_config({})
    assert D(p["plan"]["fullRound"]) > 2047
    assert D(p["plan"]["maxOrder"]) > 1024
    assert p["suggestionAvailable"]
    assert e.store.read() == before
    e.engine.configure(p["suggestedConfig"])
    e.feed.value["fee"]["atUs"] -= 31_000_000
    p = e.engine.preview_config({})
    assert not p["suggestionAvailable"] and not p["plan"]["fullCompatible"]
    with pytest.raises(Rejected, match="缺少新鲜费率"):
        e.engine.configure(dict(capitalMode="full"))


@pytest.mark.parametrize("phase", ["before_sign", "after_sign"])
def test_changed_fee_rejects_without_enlarging_frozen_amount(audit_env, phase):
    e = audit_env
    key, before = start(e)
    original = e.transport.prepare
    def change():
        e.feed.value["fee"]["rate"] = ".08"
    if phase == "after_sign":
        def prepare(order):
            value = original(order)
            change()
            return value
        e.transport.prepare = prepare
        e.engine.tick(e.feed.value, e.now)
        drain(e.engine)
    else:
        e.engine.enqueue = lambda *_: None
        e.engine.tick(e.feed.value, e.now)
        order_id = next(iter(e.store.read()["orders"]))
        change()
        e.engine._submit(order_id)
    s, _ = unchanged(e, key, before)
    order = next(iter(s["orders"].values()))
    assert order["status"] == "REJECTED" and order["reserve"] == "0" and order["budget"] == "1.08"
    assert e.transport.posts == 0 and e.transport.prepares == (phase == "after_sign")


@pytest.mark.parametrize("won", [False, True])
def test_final_rung_stops_at_eleven_or_resets_after_actual_negative_win(audit_env, won):
    e = audit_env
    key, _ = start(e, step=10)
    for book in e.feed.value["books"].values():
        book["asks"] = [[".5", "10000"]]
    with e.store.transaction() as s:
        a = s["instances"][key]["account"]
        a.update(cycleInvested="1058.805", cycleFees="35.805", cyclePnl="-1058.805", pnl="-1058.805")
        s["pnl"] = "-1058.805"
    e.engine.tick(e.feed.value, e.now)
    drain(e.engine)
    order_id = next(iter(e.store.read()["orders"]))
    f = dict(fill(quantity="2048"), price=".5", principal="1024", fee="35.84")
    e.transport.report = dict(terminal=True, originalQuantity="2048", fills=[f])
    e.engine._reconcile(order_id)
    e.engine._reconcile(order_id)
    with e.store.transaction() as s:
        labels = {"fixture-market": dict(source="CLOB tokens.winner", conditionId="0x"+"a"*64,
                                          winner="UP" if won else "DOWN", receivedUs=START+360000000)}
        e.engine._settle(s, labels, START+360000000)
        e.engine._settle(s, labels, START+360000000)
    s = e.store.read()
    a = s["instances"][key]["account"]
    assert a["step"] == 0 and a["failureStopped"] == (not won)
    assert a["wins" if won else "losses"] == 1 and len(s["cycles"]) == 1
    if won:
        assert a["negativeWinCycles"] == 1 and D(a["completedPnl"]) == D("-70.645")
        assert a["cyclePnl"] == "0"
    else:
        assert not e.engine.live_enabled
        advance(e)
        assert len(e.store.read()["orders"]) == e.transport.posts == 1


def test_real_transport_boundary_passes_one_dollar_principal_and_extra_fee():
    from dataclasses import replace
    from arbitrage_live_v2.transport import VenueTransport
    from test_transport import SDKStub, request

    sdk = SDKStub()
    original = sdk.create_market_order
    def encode(**kwargs):
        signed = original(**kwargs)
        return replace(signed, maker_amount=1000000, taker_amount=2000000)
    sdk.create_market_order = encode
    req = request()
    req["quote"] = amounts.quote([[".4", "100"]], "1", ".5", FEE, PRINCIPAL)
    req["budget"] = req["quote"]["budget"]
    transport = VenueTransport(client=sdk)
    try:
        transport.prepare(req)
        kwargs = next(v for k, v in sdk.calls if k == "sign")
        assert kwargs["amount"] == D("1.00") and kwargs["max_spend"] == "1.08"
        assert not any(k == "post" for k, _ in sdk.calls)
    finally:
        transport.close()
