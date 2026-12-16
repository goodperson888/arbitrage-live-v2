"""Offline audit: execution failures must not consume a martin11 level.

Every engine uses a temporary SQLite directory and MockTransport. Socket access
is forbidden even if a future regression accidentally tries a real SDK call.
"""

from copy import deepcopy
from decimal import Decimal as D
from importlib.metadata import version
import socket
from types import SimpleNamespace

import pytest

from arbitrage_live_v2 import order_rules
from arbitrage_live_v2.common import Rejected, canonical
from arbitrage_live_v2.engine import Engine
from arbitrage_live_v2.pricing import quote_budget
from arbitrage_live_v2.store import Store
from conftest import NOW, START, MockTransport, SnapshotFeed, bundle, drain, fill, snapshot, spec_for


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    attempted = []

    def forbidden(*args, **kwargs):
        attempted.append(True)
        raise AssertionError("This audit must never open a network connection")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    yield
    assert not attempted


@pytest.fixture
def audit_env(tmp_path, core):
    e = SimpleNamespace(core=core, store=Store(tmp_path / "audit"), feed=SnapshotFeed(),
                        transport=MockTransport(), now=NOW)
    e.transport.wallet = lambda: dict(balance="10000", allowance="10000", atUs=e.now, status="Mock")
    e.transport.clock = lambda: e.now
    e.engine = Engine(e.store, core, e.feed, transport=e.transport, allow_live=True, clock=lambda: e.now)
    yield e
    e.engine.close()
    e.store.close()


def seed(e, step, mode="A5", gap_reset=False, sizing="martin11"):
    # State fixtures represent prior settled losses; they are not historical user data.
    spec = spec_for(mode, gapReset=gap_reset, lagMs=0)
    b = bundle(e.core, spec, sizing=sizing)
    e.engine.import_bundle(canonical(b))
    instance = e.engine.activate(b["contentHash"])
    e.engine.configure(dict(baseAmount="1", allocation="10000", maxOrder="1024",
                            maxExposure="2048", maxDailyLoss="10000", maxDrawdown="10000",
                            depthHeadroomEnabled=True, minOrderPolicy="strict"))
    e.feed.value = snapshot(spec)
    lost = D(2) ** step - 1 if sizing == "martin11" else D(0)
    with e.store.transaction() as s:
        a = s["instances"][instance]["account"]
        a.update(step=step, cash=str(D(10000) - lost), cyclePnl=str(-lost), pnl=str(-lost),
                 cycleTrades=step, cycleInvested=str(lost), losses=step)
        s["pnl"] = str(-lost)
    e.engine.sync_wallet()
    e.engine.enable("开启真实交易")  # Authorizes only this isolated MockTransport.
    return instance, deepcopy(e.store.read()["instances"][instance]["account"])


MONEY_FIELDS = ("step", "cash", "pnl", "cyclePnl", "cycleInvested", "cycleTrades", "cycleFees",
                "losses", "wins", "cycleId", "failureStopped", "capLossCycles")


def unchanged(e, instance, before):
    s = e.store.read()
    a = s["instances"][instance]["account"]
    assert {k: a[k] for k in MONEY_FIELDS} == {k: before[k] for k in MONEY_FIELDS}
    assert not s["positions"] and not s["fills"] and not s["cycles"]
    assert s["instances"][instance]["config"]["maxDepthUsagePct"] == "80"
    return s, a


PHASES = ("fok_zero", "venue_reject", "before_sign", "after_sign", "timeout")


def fail_once(e, phase):
    def thin():
        for book in e.feed.value["books"].values():
            book["asks"] = [[".4", ".01"]]

    if phase == "fok_zero":
        def reject(_):
            e.transport.posts += 1
            return dict(rejected=True, code="fok_not_filled")
        e.transport.submit = reject
    elif phase == "venue_reject":
        e.transport.reject_submit = True
    elif phase == "timeout":
        e.transport.fail_submit = True
    elif phase == "after_sign":
        prepare = e.transport.prepare

        def preparing(order):
            result = prepare(order)
            thin()
            return result
        e.transport.prepare = preparing
    elif phase == "before_sign":
        enqueue = e.engine.enqueue
        e.engine.enqueue = lambda *_: None
        e.engine.tick(e.feed.value, e.now)
        e.engine.enqueue = enqueue
        key = next(iter(e.store.read()["orders"]))
        thin()
        e.engine._submit(key)
        return key
    e.engine.tick(e.feed.value, e.now)
    drain(e.engine)
    return next(iter(e.store.read()["orders"]))


@pytest.mark.parametrize("mode", ["A5", "window", "engulfing"])
@pytest.mark.parametrize("step", [0, 3, 10])
@pytest.mark.parametrize("phase", PHASES)
def test_execution_failure_keeps_exact_level_and_cycle(audit_env, mode, step, phase):
    e = audit_env
    instance, before = seed(e, step, mode)
    key = fail_once(e, phase)
    s, a = unchanged(e, instance, before)
    o = s["orders"][key]
    assert D(o["budget"]) == D(2) ** step
    assert a["attempted"] == ["fixture-market|UP"]
    if phase == "timeout":
        assert o["status"] == "UNKNOWN" and D(o["reserve"]) == D(o["budget"])
        assert a["pending"]["orderId"] == key and not e.engine.live_enabled
        with pytest.raises(Rejected):
            e.engine.enable("开启真实交易")
    else:
        assert o["status"] == "REJECTED" and o["reserve"] == "0" and a["pending"] is None
    assert e.transport.posts == int(phase not in {"before_sign", "after_sign"})
    if phase in {"before_sign", "after_sign"}:
        assert e.transport.prepares == int(phase == "after_sign")
    posts = e.transport.posts
    e.now += 1000000
    e.engine.tick(e.feed.value, e.now)
    drain(e.engine)
    unchanged(e, instance, before)
    assert e.transport.posts == posts and len(e.store.read()["orders"]) == 1


@pytest.mark.parametrize("mode", ["A5", "window", "engulfing"])
@pytest.mark.parametrize("step", [3, 10])
def test_one_dollar_probe_resize_failure_does_not_consume_a_level(audit_env, mode, step):
    e = audit_env
    instance, before = seed(e, step, mode)
    for book in e.feed.value["books"].values():
        book["asks"] = [[".4", "5"]]  # 1U succeeds, 8U/1024U cannot be quoted.
    e.engine.tick(e.feed.value, e.now)
    s, a = unchanged(e, instance, before)
    assert not s["orders"] and a["pending"] is None and a["noFills"] == 1
    assert a["attempted"] == ["fixture-market|UP"] and e.transport.posts == e.transport.prepares == 0
    assert "RESIZE_REJECTED" in {event["type"] for event in e.store.events()}


@pytest.mark.parametrize("condition", ["headroom", "minimum"])
def test_initial_execution_gate_does_not_consume_a_level_or_change_the_probe(audit_env, condition):
    e = audit_env
    instance, before = seed(e, 0)
    for book in e.feed.value["books"].values():
        if condition == "headroom":
            book["asks"] = [[".4", "2.5"]]  # 1.042U complete capacity < 1.25U required margin.
        else:
            book["minOrderSize"] = "5"  # 1U theoretical signal still exists.
    e.engine.tick(e.feed.value, e.now)
    s, a = unchanged(e, instance, before)
    assert s["probes"]["HOST_TEST|UP"]["allowed"] is True
    assert not s["orders"] and a["pending"] is None and a["noFills"] == 0
    assert a["attempted"] == ["fixture-market|UP"] and e.transport.posts == e.transport.prepares == 0
    assert "RISK_REJECTED" in {event["type"] for event in e.store.events()}


def crash_restart(e):
    """Reopen the durable DB without graceful pause rewriting its crash boundary."""
    for pool in (e.engine.pool, e.engine.read_pool, e.engine.metadata_pool):
        pool.shutdown(wait=True, cancel_futures=True)
    directory = e.store.directory
    e.store.close()
    e.store = Store(directory)
    e.engine = Engine(e.store, e.core, e.feed, transport=e.transport, allow_live=True, clock=lambda: e.now)


@pytest.mark.parametrize("step", [3, 10])
@pytest.mark.parametrize("status", ["INTENT", "PREPARED", "SUBMITTING", "ACKNOWLEDGED", "UNKNOWN"])
def test_crash_boundaries_keep_level_attempt_and_cash(audit_env, step, status):
    e = audit_env
    instance, before = seed(e, step)
    e.engine.enqueue = lambda *_: None
    e.engine.tick(e.feed.value, e.now)
    key = next(iter(e.store.read()["orders"]))
    with e.store.transaction() as s:
        s["orders"][key]["status"] = status
    saved_probes = e.store.read()["probes"]
    crash_restart(e)
    s, a = unchanged(e, instance, before)
    assert not e.engine.live_enabled and s["wallet"]["atUs"] == 0
    assert s["probes"] == saved_probes and a["attempted"] == ["fixture-market|UP"]
    if status in {"INTENT", "PREPARED"}:
        assert s["orders"][key]["status"] == "REJECTED" and a["pending"] is None
        assert s["orders"][key]["reserve"] == "0"
    else:
        assert s["orders"][key]["status"] == "UNKNOWN" and a["pending"]["orderId"] == key
        assert D(s["orders"][key]["reserve"]) == D(2) ** step
    e.now += 11000000
    e.engine.tick(e.feed.value, e.now)  # gapReset=False: delayed first tick must keep this cycle.
    unchanged(e, instance, before)
    assert e.transport.posts == 0


@pytest.mark.parametrize("step", [3, 10])
@pytest.mark.parametrize("outcome", ["zero", "loss", "win"])
def test_timeout_recovery_advances_only_after_confirmed_fill_and_official_result(audit_env, step, outcome):
    e = audit_env
    instance, before = seed(e, step)
    key = fail_once(e, "timeout")
    crash_restart(e)
    unchanged(e, instance, before)
    # No ID / no remote evidence cannot prove that the timeout was a zero fill.
    e.engine._reconcile(key)
    note = e.store.read()["orders"][key]["reconciliation"]
    assert note["status"] == "failed" and note["code"] == "query_failed"
    assert e.store.read()["orders"][key]["status"] == "UNKNOWN"
    o = e.store.read()["orders"][key]
    quantity = o["execution"]["shares"]
    e.transport.report = dict(terminal=True, originalQuantity=quantity,
                             fills=[] if outcome == "zero" else [fill(quantity=quantity)])
    e.engine.reconcile(key, remote_id="0x" + "b" * 64)
    after = e.store.read()
    assert after["instances"][instance]["account"]["step"] == step
    e.engine.apply_report(key, e.transport.report)
    assert e.store.read() == after  # Repeated terminal confirmation is idempotent.
    labels = {o["market"]["marketId"]: dict(winner="UP" if outcome == "win" else "DOWN",
              receivedUs=START + 301000000, source="CLOB tokens.winner",
              conditionId=o["market"]["conditionId"])}
    for _ in range(2):
        with e.store.transaction() as s:
            e.engine._settle(s, labels, START + 360000000)
    a = e.store.read()["instances"][instance]["account"]
    if outcome == "zero":
        unchanged(e, instance, before)
    elif outcome == "loss" and step == 10:
        assert a["step"] == 0 and a["failureStopped"] and a["capLossCycles"] == 1
    else:
        assert a["step"] == (0 if outcome == "win" else step + 1)
        assert a["losses"] == step + int(outcome == "loss")
        assert a["wins"] == int(outcome == "win")
    assert e.transport.posts == 1 and not e.engine.live_enabled


@pytest.mark.parametrize("sizing,step", [("martin11", 0), ("martin11", 3), ("martin11", 10), ("fixed", 0)])
@pytest.mark.parametrize("phase", PHASES)
def test_next_market_uses_same_budget_after_proven_zero(audit_env, sizing, step, phase):
    e = audit_env
    instance, before = seed(e, step, sizing=sizing)
    original_prepare, original_submit = e.transport.prepare, e.transport.submit
    key = fail_once(e, phase)
    if phase == "timeout":
        e.transport.report = dict(terminal=True, originalQuantity="0", fills=[])
        e.engine.reconcile(key, remote_id="0x" + "b" * 64)
    unchanged(e, instance, before)
    posts = e.transport.posts
    e.transport.prepare, e.transport.submit = original_prepare, original_submit
    e.transport.fail_submit = e.transport.reject_submit = False
    e.engine.pause()
    e.now += 300000000
    e.feed.value = snapshot(now=e.now)
    m = e.feed.value["market"]
    m.update(marketId="fixture-next", startUs=START + 300000000, endUs=START + 600000000)
    e.feed.value["feed"]["opens"][str(m["startUs"])] = dict(price=100, receivedUs=m["startUs"])
    e.engine.sync_wallet()
    e.engine.enable("开启真实交易")
    e.engine.tick(e.feed.value, e.now)
    drain(e.engine)
    s = e.store.read()
    assert len(s["orders"]) == 2 and e.transport.posts == posts + 1
    new = next(o for o in s["orders"].values() if o["market"]["marketId"] == "fixture-next")
    assert new["status"] == "ACKNOWLEDGED" and D(new["budget"]) == D(2) ** step
    assert s["instances"][instance]["account"]["step"] == step
    assert new["cycleId"] == before["cycleId"]


@pytest.mark.parametrize("step", [3, 10])
@pytest.mark.parametrize("complete", [False, True])
def test_confirmed_partial_survives_restart_without_duplicate_money_or_level(audit_env, step, complete):
    e = audit_env
    instance, _ = seed(e, step)
    e.engine.tick(e.feed.value, e.now)
    drain(e.engine)
    key = next(iter(e.store.read()["orders"]))
    o = e.store.read()["orders"][key]
    quantity = D(o["execution"]["shares"])
    first = fill(quantity="1")
    interim = dict(terminal=False, originalQuantity=str(quantity), fills=[first])
    e.engine.apply_report(key, interim)
    before = e.store.read()
    crash_restart(e)
    restored = e.store.read()
    assert restored["orders"][key]["status"] == "UNKNOWN"
    for kind in ("fills", "positions"):
        assert restored[kind] == before[kind]
    assert restored["instances"][instance]["account"] == before["instances"][instance]["account"]
    fills = [first, fill("trade2", str(quantity - 1))] if complete else [first]
    report = dict(terminal=True, originalQuantity=str(quantity), fills=fills)
    e.engine.apply_report(key, report)
    final = e.store.read()
    e.engine.apply_report(key, report)
    assert e.store.read() == final
    assert final["instances"][instance]["account"]["step"] == step
    assert len(final["fills"]) == (2 if complete else 1)
    assert final["positions"][key]["cost"] == str(sum(D(f["principal"]) + D(f["fee"]) for f in fills))
    assert bool(final["halted"]) is not complete and e.transport.posts == 1
    labels = {o["market"]["marketId"]: dict(winner="DOWN", receivedUs=START + 301000000,
              source="CLOB tokens.winner", conditionId=o["market"]["conditionId"])}
    for _ in range(2):
        with e.store.transaction() as s:
            e.engine._settle(s, labels, START + 360000000)
    a = e.store.read()["instances"][instance]["account"]
    assert a["losses"] == step + 1
    assert a["step"] == (step + 1 if step < 10 else 0)
    assert a["failureStopped"] == (step == 10) and e.transport.posts == 1


@pytest.mark.parametrize("gap_reset", [False, True])
def test_zero_fill_and_restart_gap_have_distinct_reset_reasons(audit_env, gap_reset):
    e = audit_env
    instance, before = seed(e, 3, gap_reset=gap_reset)
    fail_once(e, "fok_zero")
    unchanged(e, instance, before)
    crash_restart(e)
    unchanged(e, instance, before)  # Construction alone does not reset a cycle.
    e.now += 11000000
    e.engine.tick(e.feed.value, e.now)
    s = e.store.read()
    a = s["instances"][instance]["account"]
    assert a["step"] == (0 if gap_reset else 3)
    assert a["losses"] == 3 and e.transport.posts == 1
    if gap_reset:
        assert s["cycles"][before["cycleId"]]["status"] == "gap"
        assert s["cycles"][before["cycleId"]]["pnl"] == "-7"
    else:
        assert a["cycleId"] == before["cycleId"] and a["cyclePnl"] == "-7"


@pytest.mark.parametrize("tick,cap", [(".1", ".5"), (".01", ".43"), (".005", ".435"),
                                        (".0025", ".4325"), (".001", ".433"), (".0001", ".4333")])
@pytest.mark.parametrize("budget", ["1", "2.77", "1024"])
def test_simulation_fields_match_pinned_sdk_integer_encoding(tick, cap, budget):
    from polymarket._internal.actions.orders.market import _compute_market_order_amounts, adjust_buy_amount_for_fees
    from polymarket._internal.actions.orders.market_data import PlatformFeeInfo

    assert version("polymarket-client") == "0.22.0"
    q = quote_budget([[".4", "100000"]], budget, cap, rate=".07", exponent="1")
    rules = order_rules.constraints(dict(rate=".07", exponent="1", tickSize=tick), dict(minOrderSize=".01"))
    encoded = order_rules.check(budget, cap, q, rules)
    amount = D(q["principal"]).quantize(D(".01"), rounding="ROUND_FLOOR")
    amount = adjust_buy_amount_for_fees(amount=amount, max_spend=D(budget), price=D(cap),
                                       fee=PlatformFeeInfo(rate=D(".07"), exponent=D(1)))
    maker, taker = _compute_market_order_amounts(side="BUY", amount=amount, price=D(cap), tick_size=D(tick))
    assert (str(maker), str(taker)) == (encoded["makerAmount"], encoded["takerAmount"])
    assert D(taker) / 1000000 == D(encoded["shares"]) and encoded["feeIncluded"]
    assert D(encoded["shares"]) < D(q["quantity"])  # Quote volume is NOT the signed FOK volume.


def test_raw_official_fok_rejection_is_recognized_by_the_pinned_sdk():
    import httpx
    from arbitrage_live_v2 import fok_receipt
    from polymarket._internal.actions.orders.post import parse_order_response
    from arbitrage_live_v2.transport import VenueTransport
    from test_transport import SDKStub, request

    sdk = SDKStub()
    calls = []

    def post(signed):
        calls.append(signed)
        response = httpx.Response(200, request=httpx.Request('POST', 'https://mock.invalid/order'), json=dict(success=False,
            errorMsg="order couldn't be fully filled. FOK orders are fully filled or killed.",
            orderID="", status="", makingAmount="", takingAmount=""))
        fok_receipt.observe(response)
        return parse_order_response(response.json())
    sdk.post_order = post
    transport = VenueTransport(client=sdk)
    intent = dict(request(), remoteId=None)  # Only reconciled orders have a remote ID.
    transport.prepare(intent)
    response = transport.submit(intent)
    assert response["rejected"] and response["code"] == "fok_not_filled"
    assert response["message"] == "order couldn't be fully filled. FOK orders are fully filled or killed."
    assert len(calls) == 1
    assert response['receipt']['reason'] == 'structured'
    transport.prepare(request())
    with pytest.raises(Rejected, match='UNKNOWN'):
        transport.submit(request())  # A conflicting remote ID must block zero-fill classification.
