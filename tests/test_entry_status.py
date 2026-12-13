"""Read-only explanation must not create opportunities, unlock gates, or send orders."""

from copy import deepcopy
from decimal import Decimal
import json

import pytest

from arbitrage_live_v2.common import canonical
from conftest import NOW, START, activate, bundle, snapshot, spec_for


def activate_spec(env, spec):
    value = bundle(env.core, spec)
    env.feed.value = snapshot(spec)
    env.engine.import_bundle(canonical(value))
    return env.engine.activate(value["contentHash"])


def rows(view):
    return {c["id"]: c for g in view["groups"] for c in g["checks"]}


def test_no_active_strategy_is_explicit(env):
    v = env.engine.state()["entryStatus"]
    assert not v["available"] and v["lastDecision"] is None
    assert "激活" in v["message"] and v["candidates"] == []


@pytest.mark.parametrize("mode", ["A5", "A6", "A7", "C", "D1", "F", "P", "S1", "S3", "S13", "window", "engulfing"])
def test_explanation_uses_shared_selectors_without_any_state_transition(env, monkeypatch, mode):
    spec = spec_for(mode)
    activate_spec(env, spec)
    before, feed, events = env.store.read(), deepcopy(env.feed.value), env.store.events()
    for name in ("probe", "decide"):
        monkeypatch.setattr(env.core, name, lambda *a, **k: pytest.fail("view called a state transition"))
    view = env.engine.state()["entryStatus"]
    assert view["available"] and view["mode"] == "observe"
    if mode not in {"window", "engulfing"}:
        side, reason, features = env.core.runtime.direction(spec, feed["market"], feed["feed"], feed["data"], NOW, [])
        assert view["side"] == side
        assert (rows(view)["signal"]["status"] == "passed") == bool(side)
        if not side:
            assert rows(view)["signal"]["message"] == reason
        if "score" in features:
            assert next(f["value"] for f in view["facts"] if f["label"] == "共享核心距离分数") == features["score"]
    else:
        assert view["side"] is None and rows(view)["signal"]["status"] == "waiting"
        assert "probe" not in rows(view)
    assert env.store.read() == before and env.feed.value == feed and env.store.events() == events
    assert env.transport.posts == env.transport.prepares == 0
    assert not env.engine.live_enabled


def test_atr_distance_threshold_and_missing_data_are_visible(env):
    spec = spec_for("A5")
    activate_spec(env, spec)
    env.feed.value["feed"]["spot"]["price"] = 100.0001
    view = env.engine.state()["entryStatus"]
    assert rows(view)["signal"]["status"] == "unmet"
    facts = {f["label"]: f["value"] for f in view["facts"]}
    assert abs(facts["共享核心距离分数"]) < facts["距离阈值（取绝对值）"] == 1
    env.feed.value["data"]["rows"] = {}
    view = env.engine.state()["entryStatus"]
    assert rows(view)["signal"]["status"] == "waiting"
    assert rows(view)["data"]["status"] == "unmet"


def test_actual_decision_is_distinct_from_current_preview_and_preserves_step(env):
    key = activate(env, "martin11")
    env.engine.tick(env.feed.value, NOW)
    v = env.engine.state()["entryStatus"]
    assert v["lastDecision"]["fresh"] and v["lastDecision"]["mode"] == "observe"
    assert v["lastDecision"]["reason"] == "观察到入场机会；真实下单未开启"
    assert v["lastDecision"]["atUs"] == NOW and v["lastDecision"]["marketId"] == "fixture-market"
    assert rows(v)["dedupe"]["status"] == "unmet"
    assert env.store.read()["instances"][key]["account"]["step"] == 0
    env.engine.clock = lambda: NOW + 6_000_000
    assert not env.engine.state()["entryStatus"]["lastDecision"]["fresh"]
    env.engine.clock = lambda: NOW
    env.engine.session = "new-process"
    assert not env.engine.state()["entryStatus"]["lastDecision"]["currentSession"]
    assert env.transport.posts == env.transport.prepares == 0


def test_first_ema_rejection_is_locked_and_does_not_use_later_ema(env):
    spec = spec_for("P", emaMinutes=15)
    key = activate_spec(env, spec)
    with env.store.transaction() as s:
        s["probes"][f"{spec['id']}|UP"] = dict(side="UP", atUs=NOW - 1_000_000, allowed=False, features={})
    assert env.feed.value["data"]["ema"]["15"][0]["direction"] == "UP"
    v = env.engine.state()["entryStatus"]
    assert rows(v)["ema"]["status"] == "unmet" and "拒绝" in rows(v)["ema"]["message"]
    assert env.store.read()["instances"][key]["observer"]["attempted"] == []


@pytest.mark.parametrize("mode", ["window", "engulfing"])
def test_only_persisted_unexpired_window_is_reported_as_accepted(env, mode):
    key = activate_spec(env, spec_for(mode))
    assert rows(env.engine.state()["entryStatus"])["signal"]["status"] == "waiting"
    with env.store.transaction() as s:
        s["instances"][key]["observer"]["window"] = dict(side="DOWN", targetStartUs=START, expiresUs=NOW + 100)
    v = env.engine.state()["entryStatus"]
    assert v["side"] == "DOWN" and rows(v)["signal"]["status"] == "passed"
    env.engine.clock = lambda: NOW + 101
    assert rows(env.engine.state()["entryStatus"])["signal"]["status"] == "waiting"


def test_time_window_and_cooldown_are_separate_waits(env):
    key = activate(env)
    with env.store.transaction() as s:
        s["instances"][key]["observer"]["availableUs"] = NOW + 60_000_000
    env.feed.value["market"]["endUs"] = NOW + 10_000_000
    v = env.engine.state()["entryStatus"]
    assert rows(v)["time"]["status"] == rows(v)["cooldown"]["status"] == "waiting"


def test_minimum_preview_uses_selected_side_not_deeper_opposite_side(env):
    activate(env)
    env.engine.configure(dict(minOrderPolicy="strict"))
    env.feed.value["books"]["UP"]["minOrderSize"] = "100"
    ready = env.engine.state()
    assert next(c for c in ready["readiness"]["checks"] if c["id"] == "minimum")["passed"]
    v = ready["entryStatus"]
    assert v["side"] == "UP" and rows(v)["selected_order"]["status"] == "unmet"
    assert v["candidates"][1]["allowed"]
    assert not env.engine.live_enabled


def test_minimum_warning_is_not_a_failure_and_fee_budget_stays_one(env):
    activate(env)
    env.engine.configure(dict(baseAmount="1", minOrderPolicy="venue", depthHeadroomEnabled=False))
    for book in env.feed.value["books"].values():
        book["minOrderSize"] = "5"
    v = env.engine.state()["entryStatus"]
    assert rows(v)["selected_order"]["status"] == "passed"
    p = next(p for p in v["candidates"] if p["side"] == "UP")
    assert p["details"]["budget"] == "1" and p["details"]["minimumWarnings"]
    assert Decimal(p["details"]["principal"]) < 1


def test_missing_direction_does_not_require_both_order_sides_or_invent_passes(env):
    activate_spec(env, spec_for("A5"))
    env.feed.value["feed"]["spot"]["price"] = 100.0
    v = env.engine.state()["entryStatus"]
    assert v["side"] is None and rows(v)["selected_order"]["status"] == "waiting"
    assert len(v["candidates"]) == 2
    for status in ("passed", "unmet", "waiting"):
        assert v["counts"][status] == sum(c["status"] == status for g in v["groups"] for c in g["checks"])
    assert len(v["groups"][-1]["checks"]) == 1


def test_core_explanation_failure_never_changes_existing_gates(env, monkeypatch):
    activate(env)
    before = env.engine.state()
    monkeypatch.setattr(env.core.runtime, "direction", lambda *a, **k: (_ for _ in ()).throw(ValueError("synthetic")))
    after = env.engine.state()
    assert not after["entryStatus"]["available"]
    assert after["gates"] == before["gates"] and after["readiness"] == before["readiness"]
    assert "synthetic" not in json.dumps(after["entryStatus"])
    assert env.transport.posts == env.transport.prepares == 0


def test_stopping_live_does_not_relabel_actual_decision_as_observe(env):
    key = activate(env)
    env.engine.live_enabled = True  # Mock-only test; no credentials or real transport.
    with env.store.transaction() as s:
        s["instances"][key]["account"]["stopped"] = True
        s["instances"][key]["account"]["failureStopped"] = True
    env.engine.tick(env.feed.value, NOW)
    v = env.engine.state()["entryStatus"]
    assert not env.engine.live_enabled and v["mode"] == "observe"
    assert v["lastDecision"]["mode"] == "live" and not v["lastDecision"]["fresh"]
    assert env.transport.posts == env.transport.prepares == 0


def test_stale_first_opportunity_is_explained_without_reprobing(env):
    activate(env)
    env.engine.tick(env.feed.value, NOW)
    with env.store.transaction() as s:
        a = s["instances"][s["active"]]["observer"]
        a["attempted"] = []
    env.engine.tick(env.feed.value, NOW + 1_000_000)
    env.engine.clock = lambda: NOW + 1_000_000
    before = env.store.read()["probes"]
    v = env.engine.state()["entryStatus"]
    assert rows(v)["first_expired"]["status"] == "unmet"
    assert env.store.read()["probes"] == before
