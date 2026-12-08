from copy import deepcopy
from decimal import Decimal as D
import json

import pytest

from arbitrage_live_v2.common import Rejected, canonical
from arbitrage_live_v2.engine import finish_chain, new_account
from arbitrage_live_v2.marketdata import Features
from arbitrage_live_v2.pricing import quote_budget
from conftest import NOW, START, activate, bundle, snapshot, spec_for


def test_import_validation_and_new_instances_start_at_zero(env):
    value = bundle(env.core, sizing="martin11")
    env.engine.import_bundle(canonical(value))
    first = env.engine.activate(value["contentHash"])
    with env.store.transaction() as s:
        s["instances"][first]["account"]["step"] = 8
    second = env.engine.activate(value["contentHash"], new_instance=True)
    s = env.store.read()
    assert s["instances"][second]["account"]["step"] == 0
    assert s["instances"][first]["status"] == "archived"
    assert s["bundles"][value["contentHash"]] == value
    assert not env.engine.live_enabled


@pytest.mark.parametrize(
    "mutation", ["schema", "sourceHash", "contentHash", "unknown", "secret", "threshold"]
)
def test_invalid_bundles_are_never_stored(env, mutation):
    b = bundle(env.core, spec_for("window"))
    if mutation == "schema":
        b["schemaVersion"] = 2
    elif mutation == "sourceHash":
        b["runtime"]["sourceHash"] = "0" * 64
    elif mutation == "contentHash":
        b["contentHash"] = "0" * 64
    elif mutation == "unknown":
        b["unexpected"] = True
    elif mutation == "secret":
        b["apiKey"] = "must-not-enter-ledger"
    elif mutation == "threshold":
        b["strategy"]["definition"]["threshold"] = 8
    with pytest.raises(Rejected):
        env.engine.import_bundle(canonical(b))
    assert not env.store.read()["bundles"]


@pytest.mark.parametrize(
    "raw",
    [
        b'{"schemaVersion":1,"schemaVersion":1}',
        b'{"x":NaN}',
        b'{"x":Infinity}',
        b"[]",
        b"\xff",
        b"x" * 262145,
    ],
    ids=["duplicate-keys", "nan", "infinity", "array", "invalid-utf8", "over-size-limit"],
)
def test_strict_data_only_json(env, raw):
    with pytest.raises(Rejected):
        env.engine.import_bundle(raw)
    assert not env.store.read()["bundles"]


def test_runtime_overrides_preserve_original_bundle_and_hash(env):
    key = activate(env)
    before = env.store.read()
    env.engine.configure(dict(baseAmount="3", maxOrder="20"))
    after = env.store.read()
    assert before["bundles"] == after["bundles"]
    assert before["instances"][key]["configHash"] != after["instances"][key]["configHash"]


def test_all_81_paper_definitions_and_both_sizings_match_host_decisions(env):
    # Read-only oracle: the actual paper adapter calls the same extracted core.
    # Compile only the actual adapter methods: importing arb_research.live also starts
    # loading the research application's dependency tree. No research deps belong here.
    import ast

    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[2]
        / "arbitrage-research/src/arb_research/live/candidates/inventory.py"
    )
    if not path.is_file():
        pytest.skip("Upstream paper adapter is intentionally absent from the standalone repository")
    tree = ast.parse(path.read_text(encoding="utf-8"))
    original = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "InventoryEngine")
    methods = [
        n
        for n in original.body
        if isinstance(n, ast.FunctionDef) and n.name in {"_probe", "_decision", "_finish_chain"}
    ]
    wrapper = ast.Module(
        body=[ast.ClassDef(name="PaperAdapter", bases=[], keywords=[], body=methods, decorator_list=[])],
        type_ignores=[],
    )
    namespace = dict(portable_probe=env.core.runtime.probe, portable_decide=env.core.runtime.decide, D=D)
    exec(compile(ast.fix_missing_locations(wrapper), str(path), "exec"), namespace)
    InventoryEngine = namespace["PaperAdapter"]
    REGISTRY = json.loads(path.with_name("inventory_registry.json").read_text(encoding="utf-8"))
    assert len(REGISTRY["strategies"]) == 81
    fields = ("pending", "window", "seenTrigger", "attempted", "step", "stopped", "noFills")
    comparisons = 0
    for spec in REGISTRY["strategies"]:
        for sizing in ("fixed", "martin11"):
            for scenario in ("normal", "resize", "stale", "ema_rejected"):
                snap = snapshot(spec)
                account = new_account("same", sizing, "2047")
                account["step"] = 4 if scenario == "resize" else 0
                if scenario == "resize":
                    for book in snap["books"].values():
                        book["asks"] = [[".4", "3"]]
                if scenario == "stale":
                    for book in snap["books"].values():
                        book["sourceUs"] -= 3000000
                if scenario == "ema_rejected":
                    for rows in snap["data"]["ema"].values():
                        rows[0]["direction"] = "DOWN"
                paper = InventoryEngine.__new__(InventoryEngine)
                paper.probes, paper.trail = {}, [dict(price=100.0, receivedUs=NOW - 60000000)]
                paper_events, live_events = [], []
                paper._event = lambda kind, at, a=None, **details: paper_events.append(
                    (kind, deepcopy(details))
                )
                paper_account, host_account = deepcopy(account), deepcopy(account)
                args = (spec, snap["market"], snap["books"], snap["feed"], snap["data"], NOW)
                paper._probe(*args)
                expected = paper._decision(paper_account, *args)
                probes = {}

                def q(levels, amount, cap):
                    return quote_budget(levels, amount, cap, rate=".07", exponent="1")

                env.core.probe(*args, paper.trail, probes, quote_budget=q)
                actual = env.core.decide(
                    host_account,
                    *args,
                    paper.trail,
                    probes,
                    emit=lambda kind, **details: live_events.append((kind, deepcopy(details))),
                    finish_chain=lambda r: finish_chain(host_account, r),
                    quote_budget=q,
                )
                # The paper _probe event is a host event, compare decision events after it.
                assert actual == expected, (spec["id"], sizing, scenario)
                assert {k: host_account[k] for k in fields} == {k: paper_account[k] for k in fields}
                assert probes == paper.probes
                assert live_events == [e for e in paper_events if e[0] != "PROBE_SEEN"]
                comparisons += 1
    assert comparisons == 648


def test_host_tick_records_first_ema_rejection_and_does_not_find_later(env):
    spec = spec_for(emaMinutes=15)
    b = bundle(env.core, spec)
    env.engine.import_bundle(canonical(b))
    key = env.engine.activate(b["contentHash"])
    snap = snapshot(spec)
    snap["data"]["ema"]["15"][0]["direction"] = "DOWN"
    env.engine.tick(snap, NOW)
    snap["data"]["ema"]["15"][0]["direction"] = "UP"
    for book in snap["books"].values():
        book.update(sourceUs=NOW + 1000000, receivedUs=NOW + 1000000)
    env.engine.tick(snap, NOW + 1000000)
    s = env.store.read()
    assert not next(iter(s["probes"].values()))["allowed"]
    assert not s["orders"]
    assert "EMA拒绝" in s["instances"][key]["reason"]


def test_shared_features_checkpoint_and_future_candle_gate(core):
    features = Features(core)
    from arb_research.portable_strategy.features import FeatureState

    oracle = FeatureState()
    for i in range(1500):
        at = START - 1500 * 60000000 + i * 60000000
        close = 100.0 + (i % 80) / 10
        bar = dict(openUs=at, endUs=at + 60000000, open=100.0, high=109.0, low=99.0, close=close)
        features.minute(bar, at + 60000000 + 1000000)
        oracle.accept_bar(bar, at + 60000000 + 1000000)
    assert features.snapshot() == dict(rows=oracle.rows, ema=oracle.ema, five=oracle.five)
    restored = Features(core, json.loads(canonical(features.checkpoint())))
    assert restored.snapshot() == features.snapshot()
    with pytest.raises(Rejected):
        features.minute(dict(bar, openUs=START, endUs=START + 60000000), START + 1000000)


def test_observe_mode_records_intents_without_orders_or_fake_performance(env):
    key = activate(env)
    env.engine.tick(env.feed.value, NOW)
    state = env.store.read()
    assert not state["orders"] and not state["positions"] and not state["fills"]
    assert state["pnl"] == "0" and state["instances"][key]["account"]["step"] == 0
    assert any(e["type"] == "OBSERVED_INTENT" for e in env.store.events())
    assert env.transport.posts == 0


def test_explicit_missing_core_does_not_silently_fall_back(tmp_path):
    from arbitrage_live_v2.core import PortableCore

    c = PortableCore(tmp_path / "missing-core")
    assert not c.status["ready"]
    with pytest.raises(Rejected):
        c.require()
