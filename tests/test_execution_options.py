"""Execution options: temporary ledgers, SDK pure encoding, zero external access."""

from copy import deepcopy
from decimal import Decimal as D

import pytest

from arbitrage_live_v2 import liquidity_guard, order_rules
from arbitrage_live_v2.common import Rejected, digest
from arbitrage_live_v2.core import run_config_hash
from arbitrage_live_v2.pricing import quote_budget
from conftest import START, drain, fill, snapshot, spec_for
from test_fok_step_audit import (
    audit_env as audit_env, crash_restart, fail_once, no_network as no_network, seed, unchanged,
)


def start(e, *, mode="A5", step=0, sizing="martin11", enabled=True, **options):
    instance, before = seed(e, step, mode, sizing=sizing)
    e.engine.pause()
    e.engine.configure(dict(depthHeadroomEnabled=False, minOrderPolicy="venue", fokRetryEnabled=enabled,
                            **options))
    for book in e.feed.value["books"].values():
        book["minOrderSize"] = "5"
    e.engine.sync_wallet()
    e.engine.enable("开启真实交易")  # The only transport is MockTransport.
    return instance, before


def settle_jobs(e):
    drain(e.engine)
    drain(e.engine)  # A zero-fill response schedules a fresh wallet read on the read lane.


def advance(e, seconds=1, mode="A5", mutate=None):
    old_books = deepcopy(e.feed.value["books"])
    e.now += seconds * 1_000_000
    e.feed.value = snapshot(spec_for(mode, gapReset=False, lagMs=0), now=e.now)
    for side, book in e.feed.value["books"].items():
        book.update({k: old_books[side][k] for k in ("asks", "tickSize", "minOrderSize")})
    if mutate:
        mutate(e.feed.value)
    e.engine.tick(e.feed.value, e.now)
    settle_jobs(e)


@pytest.mark.parametrize("mode", ["A5", "window", "engulfing"])
@pytest.mark.parametrize("step", [0, 3, 10])
@pytest.mark.parametrize("enabled", [False, True])
def test_zero_fill_retry_is_bounded_and_preserves_signal_budget_cycle_and_level(audit_env, mode, step, enabled):
    e = audit_env
    instance, before = start(e, mode=mode, step=step, enabled=enabled)
    fail_once(e, "fok_zero")
    settle_jobs(e)
    saved_probes = deepcopy(e.store.read()["probes"])
    for _ in range(6):
        advance(e, mode=mode)
    s, a = unchanged(e, instance, before)
    assert e.transport.posts == e.transport.prepares == (3 if enabled else 1)
    orders = sorted(s["orders"].values(), key=lambda o: o["attempt"])
    assert [o["attempt"] for o in orders] == ([1, 2, 3] if enabled else [1])
    assert len({o["id"] for o in orders}) == len(orders)
    assert all(o["rootOrderId"] == orders[0]["id"] and o["budget"] == str(2**step) for o in orders)
    assert all(o["status"] == "REJECTED" and o["reserve"] == "0" for o in orders)
    assert len({o["decisionId"] for o in orders}) == 1
    assert s["probes"] == saved_probes and a["attempted"] == ["fixture-market|UP"]
    assert not s["instances"][instance].get("executionRetry") and e.engine.reserves(s) == 0
    if enabled:
        assert all(o["retryContext"] for o in orders[1:])
        assert all(o["firstCreatedUs"] == orders[0]["createdUs"] for o in orders)


def test_fixed_one_dollar_keeps_fee_inclusive_budget_and_records_minimum_warning(audit_env):
    e = audit_env
    instance, before = start(e, sizing="fixed")
    first = fail_once(e, "fok_zero")
    settle_jobs(e)
    e.transport.submit = lambda _: dict(remoteId="0x" + "d" * 64, tradeIds=["trade2"])
    advance(e)
    s, _ = unchanged(e, instance, before)
    orders = list(s["orders"].values())
    assert e.transport.posts == 1  # The second lambda deliberately does not increment the stub counter.
    assert len(orders) == 2
    last = next(o for o in orders if o["id"] != first)
    assert last["status"] == "ACKNOWLEDGED" and last["budget"] == "1"
    assert last["retryOf"] == first and not s["instances"][instance].get("executionRetry")
    for order in orders:
        execution = order["execution"]
        assert execution["minimumWarnings"] and execution["feeIncluded"]
        assert D(execution["principal"]) < 1 and D(order["quote"]["cost"]) <= 1
    advance(e)
    assert len(e.store.read()["orders"]) == 2  # Accepted orders never arm another retry.


@pytest.mark.parametrize("phase", ["timeout", "venue_reject", "before_sign", "after_sign"])
def test_only_explicit_fok_zero_can_arm_retries(audit_env, phase):
    e = audit_env
    instance, before = start(e)
    key = fail_once(e, phase)
    settle_jobs(e)
    posts = e.transport.posts
    for _ in range(3):
        advance(e)
    s, _ = unchanged(e, instance, before)
    assert len(s["orders"]) == 1 and e.transport.posts == posts
    assert not s["instances"][instance].get("executionRetry")
    if phase == "timeout":
        assert s["orders"][key]["status"] == "UNKNOWN" and s["orders"][key]["reserve"] == "1"
        assert not e.engine.live_enabled


@pytest.mark.parametrize("change", ["pause", "restart", "activate", "expired", "direction", "window",
                                     "clock", "market", "config", "stopped", "cycle", "source"])
def test_retry_cannot_survive_changed_authority_or_original_signal(audit_env, change):
    e = audit_env
    mode = "window" if change == "window" else "A5"
    instance, before = start(e, mode=mode, step=3)
    fail_once(e, "fok_zero")
    settle_jobs(e)
    assert e.store.read()["instances"][instance].get("executionRetry")
    mutate = None
    if change == "pause":
        e.engine.pause()
        e.engine.sync_wallet()
        e.engine.enable("开启真实交易")
    elif change == "restart":
        crash_restart(e)
        e.engine.sync_wallet()
        e.engine.enable("开启真实交易")
    elif change == "activate":
        e.engine.activate(e.store.read()["instances"][instance]["contentHash"])
        e.engine.sync_wallet()
        e.engine.enable("开启真实交易")
    elif change in {"window", "config", "stopped", "cycle", "source"}:
        with e.store.transaction() as s:
            inst = s["instances"][instance]
            if change == "window":
                inst["account"]["window"]["expiresUs"] = e.now
            elif change == "config":
                inst["config"]["maxDepthUsagePct"] = "60"
                inst["configHash"] = run_config_hash(s["bundles"][inst["contentHash"]], inst["config"])
            elif change == "stopped":
                inst["account"]["stopped"] = True
            elif change == "cycle":
                inst["account"]["cycleId"] = "changed"
            else:
                next(iter(s["orders"].values()))["confirmedQuantity"] = "0.01"
    elif change == "direction":
        def mutate(snap):
            snap["feed"]["spot"]["price"] = 99
    elif change == "clock":
        def mutate(snap):
            snap["feed"]["timeSync"]["generation"] = 2
    elif change == "market":
        def mutate(snap):
            snap["market"]["marketId"] = "changed"
    advance(e, seconds=5 if change == "expired" else 1, mode=mode, mutate=mutate)
    s = e.store.read()
    if change == "market":
        # A genuinely different market can create its own first opportunity.
        assert all(o["attempt"] == 1 and o["rootOrderId"] == o["id"] for o in s["orders"].values())
    else:
        assert len(s["orders"]) == 1 and e.transport.posts == 1
    retry = s["instances"][instance].get("executionRetry")
    if change == "market" and retry:
        assert s["orders"][retry["rootOrderId"]]["market"]["marketId"] == "changed"
    else:
        assert not retry
    assert s["instances"][instance]["account"]["step"] == before["step"]
    assert any(event["type"] == "FOK_RETRY_STOPPED" for event in e.store.events())


@pytest.mark.parametrize("failure", ["balance", "daily", "depth", "stale", "minimum"])
def test_retry_waits_without_posting_and_never_extends_its_deadline(audit_env, failure):
    e = audit_env
    instance, before = start(e, step=3)
    fail_once(e, "fok_zero")
    settle_jobs(e)
    expiry = e.store.read()["instances"][instance]["executionRetry"]["expiresUs"]
    if failure in {"balance", "daily"}:
        with e.store.transaction() as s:
            if failure == "balance":
                s["wallet"]["balance"] = "0.5"
            else:
                inst = s["instances"][instance]
                s["config"]["maxDailyLoss"] = inst["config"]["maxDailyLoss"] = "10"
                # Synthetic other settled losses on the same UTC day, not the zero-fill attempt.
                day = e.engine.state()["capital"]["projection"]["dayUtc"]
                s["daily"][day] = "-7"
    if failure == "minimum":
        # A reviewed mode change invalidates retries; a metadata change alone does not.
        e.engine.pause()
        e.engine.configure(dict(minOrderPolicy="strict"))
        e.engine.sync_wallet()
        e.engine.enable("开启真实交易")
        advance(e)
    else:
        def mutate(snap):
            if failure == "depth":
                snap["books"]["UP"]["asks"] = [[".4", "3"]]
            elif failure == "stale":
                snap["books"]["DOWN"]["receivedUs"] = e.now - 3_000_000
        advance(e, mutate=mutate)
        retry = e.store.read()["instances"][instance].get("executionRetry")
        assert retry and retry["expiresUs"] == expiry
        advance(e, seconds=4)
    s, _ = unchanged(e, instance, before)
    assert e.transport.posts == 1 and len(s["orders"]) == 1
    assert not s["instances"][instance].get("executionRetry")


@pytest.mark.parametrize("phase", ["before_sign", "after_sign", "expired_after_sign", "signal_after_sign"])
def test_each_retry_rechecks_before_sign_and_before_post(audit_env, phase):
    e = audit_env
    instance, before = start(e)
    fail_once(e, "fok_zero")
    settle_jobs(e)
    original = e.transport.prepare
    if phase == "before_sign":
        enqueue = e.engine.enqueue
        e.engine.enqueue = lambda *_: None
        advance(e)
        e.engine.enqueue = enqueue
        for book in e.feed.value["books"].values():
            book["asks"] = [[".4", ".01"]]
        key = next(o["id"] for o in e.store.read()["orders"].values() if o["attempt"] == 2)
        e.engine._submit(key)
    else:
        def prepare(order):
            value = original(order)
            if phase == "after_sign":
                e.feed.value["books"]["UP"]["asks"] = [[".4", ".01"]]
            elif phase == "expired_after_sign":
                e.now += 5_000_000
                e.feed.value = snapshot(now=e.now)
            else:
                e.feed.value["feed"]["spot"]["price"] = 99
            return value
        e.transport.prepare = prepare
        advance(e)
    s, _ = unchanged(e, instance, before)
    assert e.transport.posts == 1
    assert len(s["orders"]) == 2 and all(o["status"] == "REJECTED" for o in s["orders"].values())
    assert not s["instances"][instance].get("executionRetry") and e.engine.reserves(s) == 0


@pytest.mark.parametrize("policy", ["venue", "strict"])
def test_one_dollar_minimum_mode_does_not_change_encoded_amount_or_add_fees(policy):
    fee = dict(rate=".07", exponent="1", tickSize=".01")
    rules = order_rules.constraints(fee, dict(minOrderSize="5"), dict(minOrderPolicy=policy))
    quote = quote_budget([[".4", "100"]], "1", ".5", rate=".07", exponent="1")
    if policy == "strict":
        with pytest.raises(Rejected, match="小于CLOB最小"):
            order_rules.check("1", ".5", quote, rules)
    else:
        result = order_rules.check("1", ".5", quote, rules)
        assert result["makerAmount"] == "950000" and result["takerAmount"] == "1900000"
        assert result["budget"] == "1" and result["minimumWarnings"]
        assert D(result["principal"]) + D(result["shares"]) * D(".0175") <= 1
        with pytest.raises(Rejected, match="tick"):
            order_rules.check("1", ".505", quote, rules)
        with pytest.raises(Rejected, match="不一致"):
            order_rules.check("1", ".5", quote, rules, encoded=(1000000, 1900000))


def test_headroom_switch_is_explicit_and_never_counts_price_above_cap():
    levels, fee = [[".4", "2.5"], [".51", "99999"]], dict(rate=".07", exponent="1")
    off = liquidity_guard.evaluate(levels, "1", ".5", fee, dict(depthHeadroomEnabled=False))
    on = liquidity_guard.evaluate(levels, "1", ".5", fee, dict(depthHeadroomEnabled=True))
    assert off["allowed"] and not on["allowed"]
    assert off["eligibleLevels"] == on["eligibleLevels"] == 1
    assert off["maxDepthUsagePct"] == "80" and off["effectiveUsagePct"] == "100"


@pytest.mark.parametrize("changes", [dict(fokRetryEnabled="yes"), dict(depthHeadroomEnabled=1),
                                     dict(fokMaxRetries="1.5"), dict(fokMaxRetries=6),
                                     dict(fokRetryIntervalMs=500), dict(fokRetryIntervalMs=1500),
                                     dict(fokRetryWindowMs=11000), dict(minOrderPolicy="skip_all"),
                                     dict(fokRetryEnabled=True, fokMaxRetries=0)])
def test_invalid_execution_options_are_rejected_without_state_change(audit_env, changes):
    e = audit_env
    start(e)
    e.engine.pause()
    before = e.store.read()
    with pytest.raises(Rejected):
        e.engine.configure(changes)
    assert e.store.read() == before


def test_v1_migration_preserves_saved_policy_money_and_audit_and_requires_review(audit_env):
    e = audit_env
    instance, before = start(e, step=3)
    e.engine.pause()
    with e.store.transaction() as s:
        s["executionPolicyVersion"] = 1
        for cfg in (s["config"], s["instances"][instance]["config"]):
            for name in liquidity_guard.DEFAULTS:
                cfg.pop(name)
            cfg["executionPolicyVersion"] = 1
            cfg["maxDepthUsagePct"] = "80"
        s["instances"][instance]["configHash"] = digest({"legacy": s["instances"][instance]["config"]})
        old_hash = s["instances"][instance]["configHash"]
    original_events = list(e.store.db.execute("SELECT seq,body,hash FROM events ORDER BY seq"))
    crash_restart(e)
    s, _ = unchanged(e, instance, before)
    cfg = s["instances"][instance]["config"]
    assert cfg["depthHeadroomEnabled"] and cfg["minOrderPolicy"] == "strict" and not cfg["fokRetryEnabled"]
    assert cfg["maxDepthUsagePct"] == "80" and s["executionPolicyVersion"] == 2
    assert s["instances"][instance]["configHash"] != old_hash and not e.engine.live_enabled
    assert list(e.store.db.execute("SELECT seq,body,hash FROM events WHERE seq<=? ORDER BY seq",
                                   (original_events[-1][0],))) == original_events
    e.store.verify_events()
    migrations = sum(event["type"] == "EXECUTION_CONFIG_MIGRATED" for event in e.store.events())
    crash_restart(e)
    assert sum(event["type"] == "EXECUTION_CONFIG_MIGRATED" for event in e.store.events()) == migrations


def test_submit_errors_keep_useful_minimum_details_and_scrub_possible_secrets():
    from polymarket.errors import RequestRejectedError
    from arbitrage_live_v2.transport import VenueTransport, rejection_message
    from test_transport import SDKStub, request

    for text in ("private_key=do-not-log", "authorization=do-not-log", "a" * 64,
                 "https://example.invalid/signed-order"):
        assert text not in rejection_message(text)
    sdk = SDKStub()

    def rejected(order):
        raise RequestRejectedError("minimum market buy amount is $1", status=400)

    sdk.post_order = rejected
    transport = VenueTransport(client=sdk)
    try:
        transport.prepare(request())
        with pytest.raises(Rejected, match=r"UNKNOWN.*minimum market buy amount is \$1"):
            transport.submit(request())
        assert not transport.prepared
    finally:
        transport.close()


@pytest.mark.parametrize("outcome", ["timeout", "minimum", "contradictory"])
def test_retry_failure_does_not_repeat_unknown_or_non_liquidity_rejection(audit_env, outcome):
    e = audit_env
    instance, before = start(e, step=3)
    fail_once(e, "fok_zero")
    settle_jobs(e)

    def submit(order):
        e.transport.posts += 1
        if outcome == "timeout":
            raise TimeoutError("mock timeout")
        if outcome == "contradictory":
            return dict(rejected=True, code="fok_not_filled", remoteId="0x" + "e" * 64, tradeIds=["trade"])
        return dict(rejected=True, code="invalid_amount")

    e.transport.submit = submit
    advance(e)
    for _ in range(3):
        advance(e)
    s, _ = unchanged(e, instance, before)
    orders = sorted(s["orders"].values(), key=lambda o: o["attempt"])
    assert len(orders) == 2 and e.transport.posts == 2
    assert not s["instances"][instance].get("executionRetry")
    last = orders[-1]
    if outcome in {"timeout", "contradictory"}:
        assert last["status"] == "UNKNOWN" and D(last["reserve"]) == 8
        assert not e.engine.live_enabled
        # A later proven zero reconciliation still never arms automatic retries.
        e.transport.report = dict(terminal=True, originalQuantity=last["execution"]["shares"], fills=[])
        e.engine.reconcile(last["id"], remote_id="0x" + "e" * 64)
        assert not e.store.read()["instances"][instance].get("executionRetry")
    else:
        assert last["status"] == "REJECTED" and last["reserve"] == "0"


@pytest.mark.parametrize("step", [0, 3, 10])
@pytest.mark.parametrize("complete", [True, False])
def test_retry_real_fill_is_accounted_once_and_settled_once(audit_env, step, complete):
    e = audit_env
    instance, _ = start(e, step=step)
    fail_once(e, "fok_zero")
    settle_jobs(e)

    def submit(order):
        e.transport.posts += 1
        return dict(remoteId="0x" + "d" * 64, tradeIds=["retry-trade"])

    e.transport.submit = submit
    advance(e)
    order = next(o for o in e.store.read()["orders"].values() if o["attempt"] == 2)
    quantity = D(order["execution"]["shares"])
    confirmed = quantity if complete else quantity / 2
    report = dict(terminal=True, originalQuantity=str(quantity), fills=[fill("retry-trade", quantity=str(confirmed))])
    e.engine.apply_report(order["id"], report)
    before_duplicate = e.store.read()
    e.engine.apply_report(order["id"], report)
    assert e.store.read() == before_duplicate
    assert e.store.read()["instances"][instance]["account"]["step"] == step
    assert not e.store.read()["instances"][instance].get("executionRetry")
    if not complete:
        assert not e.engine.live_enabled
    labels = {order["market"]["marketId"]: dict(winner="DOWN", receivedUs=START + 301000000,
              source="CLOB tokens.winner", conditionId=order["market"]["conditionId"])}
    for _ in range(2):
        with e.store.transaction() as s:
            e.engine._settle(s, labels, START + 360000000)
    a = e.store.read()["instances"][instance]["account"]
    assert a["losses"] == step + 1 and e.transport.posts == 2
    assert a["step"] == (0 if step == 10 else step + 1)
    assert a["failureStopped"] == (step == 10)
    assert D(e.store.read()["orders"][order["id"]]["confirmedCost"]) == confirmed * D(".4168")


@pytest.mark.parametrize('mode,sizing,step', [('A5','fixed',0), ('A5','martin11',3),
                                              ('window','martin11',10), ('engulfing','martin11',1)])
@pytest.mark.parametrize('phase', ['before_sign', 'after_sign'])
def test_local_recheck_reuses_original_opportunity_then_counts_only_actual_fok(audit_env, mode, sizing, step, phase):
    e = audit_env
    instance, before = start(e, mode=mode, sizing=sizing, step=step, localBookRecheck=True, fokMaxRetries=1)
    prepare = e.transport.prepare
    first = fail_once(e, phase)
    e.transport.prepare = prepare
    s = e.store.read()
    assert s['instances'][instance]['unsentRecheck'] == first and e.transport.posts == 0
    advance(e, mode=mode)  # depth still too thin
    assert len(e.store.read()['orders']) == 1
    def reject(_):
        e.transport.posts += 1
        return dict(rejected=True, code='fok_not_filled')
    e.transport.submit = reject
    e.feed.value['books']['UP']['asks'] = [['.40', '10000']]
    for _ in range(4):
        advance(e, mode=mode)
    after, account = unchanged(e, instance, before)
    orders = sorted(after['orders'].values(), key=lambda o: o['attempt'])
    assert len(orders) == 3 and e.transport.posts == 2
    assert orders[1]['retryOf'] == first and orders[2]['retryOf'] == orders[1]['id']
    assert orders[1]['decisionId'] != orders[0]['decisionId']
    assert all(o['nominalAmount'] == str(2**step) and o['side']=='UP' for o in orders)
    assert after['probes'] == s['probes'] and account['attempted'] == ['fixture-market|UP']
    assert not after['instances'][instance].get('unsentRecheck')


@pytest.mark.parametrize('cause', ['off','pause','subscription','level','probe','veto','unknown','signal'])
def test_local_recheck_cannot_be_chained_or_follow_stale_evidence(audit_env, cause):
    e = audit_env
    instance, _ = start(e, localBookRecheck=cause != 'off')
    fail_once(e, 'before_sign')
    if cause == 'pause':
        e.engine.pause()
        e.engine.enable('开启真实交易')
    if cause in ('level', 'probe'):
        with e.store.transaction() as s:
            if cause == 'level':
                s['instances'][instance]['account']['step'] += 1
            else:
                next(iter(s['probes'].values()))['allowed'] = False
    if cause == 'veto':
        original = e.transport.prepare
        def move(order):
            e.feed.value['books']['UP']['asks'] = [['.40','.01']]
            return original(order)
        e.transport.prepare = move
    e.transport.fail_submit = cause == 'unknown'
    def renew(snap):
        snap['books']['UP']['asks'] = [['.40','10000']]
        if cause == 'subscription':
            snap['feed']['bookGeneration'] = 1
        if cause == 'signal':
            snap['feed']['spot'] = None
    advance(e, mutate=renew)
    advance(e, mutate=lambda s: s['books']['UP'].update(asks=[['.40','10000']]))
    state = e.store.read()
    assert len(state['orders']) == (2 if cause in ('veto','unknown') else 1)
    assert e.transport.posts == int(cause == 'unknown')
    assert not state['instances'][instance].get('unsentRecheck')
    if cause == 'unknown':
        assert not e.engine.live_enabled and any(o['status']=='UNKNOWN' for o in state['orders'].values())
