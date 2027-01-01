"""Offline customer handoff: no account/network access, including during HTTP export."""

from copy import deepcopy
import json
from pathlib import Path
import re
from threading import Thread
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

import pytest

from arbitrage_live_v2 import client_comparison as client
from arbitrage_live_v2.common import canonical, Rejected
from arbitrage_live_v2.server import make_server
from conftest import NOW, START, activate, bundle, drain, fill, placed, spec_for

WINDOW = dict(startUs=START, endUs=START + 300000000)


def first(table):
    return next(iter(table.values()))


def test_original_instance_then_switch_and_export_again(env):
    iid, oid = placed(env, "martin11")
    old = client.report(env.store, WINDOW)
    order = first(old["orders"])
    assert order["status"] == "ACKNOWLEDGED" and not old["positions"] and not old["fills"]
    assert order["id"] != oid and order["instanceId"] != iid
    env.engine.apply_report(oid, dict(terminal=True, fills=[fill()], originalQuantity="2"))
    snap = deepcopy(env.feed.value)
    snap["labels"] = {
        snap["market"]["marketId"]: dict(
            winner="UP",
            receivedUs=START + 301000000,
            source="CLOB tokens.winner",
            conditionId=snap["market"]["conditionId"],
        )
    }
    env.engine.clock = lambda: START + 360000000
    env.engine.tick(snap, env.engine.clock())
    env.engine.pause("mock")
    alt = bundle(env.core, spec_for(id="ALTERNATE"), sizing="fixed")
    env.engine.import_bundle(canonical(alt))
    env.engine.activate(alt["contentHash"])
    after = client.report(env.store, WINDOW)
    assert old["deviceId"] == after["deviceId"] and old["orders"].keys() == after["orders"].keys()
    assert first(after["positions"])["pnl"] == "1.1664" and first(after["fills"])["orderId"] == order["id"]
    assert len(after["instances"]) == 1 and first(after["orders"])["status"] == "FILLED"
    both = client.report(env.store, dict(WINDOW, endUs=env.engine.clock() + 1))
    assert len(both["instances"]) == 2 and len(both["orders"]) == 1
    profile = both["instances"][order["instanceId"]]
    assert profile["sizing"] == "martin11" and profile["strategyId"] == "HOST_TEST"
    assert {i["strategyId"] for i in both["instances"].values()} == {"ALTERNATE", "HOST_TEST"}
    assert all(t["atUs"] < START + 300000000 for t in both["observations"])
    assert not any(e["type"] == "ENTRY_CHECK" and e["atUs"] >= START + 300000000 for e in both["events"])


def test_scoped_projection_observation_and_exclusion(env):
    iid, oid = placed(env)
    secret = "wallet-secret-test"
    with env.store.transaction() as state:
        raw = state["orders"][oid]
        decision = raw["decisionId"]
        raw.update(reason=secret, accountIdentity=secret, rawReceipt=dict(error=secret))
        raw["comparisonEvidence"]["decisionSnapshot"]["books"]["UP"]["asks"].append([secret, secret])
        state["orders"]["manual-copy"] = dict(raw, id="manual-copy", manualTest=True)
        env.store.event("SEND_GATE_REJECTED", orderId="manual-copy", manualTest=True, reasons=[secret])
        env.store.event("RISK_REJECTED", instanceId=iid, reasons=["校时挂起" + secret])
    before = env.store.db.total_changes
    packet = client.report(env.store, dict(startUs=NOW, endUs=NOW + 1))
    assert env.store.db.total_changes == before
    assert len(packet["orders"]) == 1 and len(packet["observations"]) == 1
    assert packet["comparisonPolicy"]["allowDifferentRuntimeConfig"] is True
    assert packet["comparisonPolicy"]["evidence"]["fullSecondBySecondSnapshots"] is False
    assert not any(e["type"] == "SEND_GATE_REJECTED" for e in packet["events"])
    assert packet["events"][-1]["details"]["reasons"] == ["校时挂起"]
    assert packet["events"][-1]["details"]["reasonEvidence"] == {
        "available": True, "matched": True, "inputCount": 1
    }
    order = first(packet["orders"])
    ev = order["comparisonEvidence"]
    context = order["comparisonContext"]
    assert context["allowDifferentRuntimeConfig"] is True
    assert context["runtime"]["amountMode"] in ("principal", "total")
    assert context["evidence"]["mode"] == "candidate_window"
    assert context["evidence"]["networkRequestsAdded"] is False
    assert order["orderType"] == "FOK" and ev["decisionSnapshot"]["books"]["UP"]["asks"] == [[".40", "10000"]]
    assert order["decisionId"] == ev["decisionId"] != decision
    assert packet["observations"][0]["decisionTrace"]["instanceId"] == order["instanceId"]
    assert re.fullmatch("[a-f0-9]{32}", packet["deviceId"])
    text = canonical(packet).decode()
    for value in (
        iid,
        oid,
        decision,
        secret,
        "source-only",
        "tokenId",
        "tokenByOutcome",
        "remoteId",
        "accountIdentity",
        "conditionId",
        "rawReceipt",
        "accountBefore",
        "signature",
        "exchangeOrderId",
        "wallet",
    ):
        assert value not in text


def test_missing_identity_invalid_range_and_limit(env, monkeypatch):
    with pytest.raises(Rejected, match="没有可核实"):
        client.report(env.store, WINDOW)
    with pytest.raises(Rejected, match="24 小时"):
        client.report(env.store, dict(WINDOW, endUs=START + 86400000001))
    activate(env)
    env.engine.tick(env.feed.value, NOW)
    packet = client.report(env.store, WINDOW)
    assert not packet["orders"] and first(packet["instances"])["sizing"] == "fixed"
    assert any(
        e["type"] == "ENTRY_CHECK" and e["details"]["decisionTrace"]["mode"] == "observe"
        for e in packet["events"]
    )
    monkeypatch.setattr(client, "LIMIT", 50)
    with pytest.raises(Rejected, match="缩短"):
        client.report(env.store, WINDOW)


def test_original_81_identity_with_prior_enable_and_new_configuration(env):
    b = env.core.bundle.build_bundle(
        spec_for(id="T073_A5_NONE"),
        source="inventory",
        account_id="inventory-paper-v1:T073_A5_NONE:martin11",
        registry_fingerprint="b" * 64,
        definition_version="T087-v1",
        sizing="martin11",
    )
    env.engine.import_bundle(canonical(b))
    env.engine.activate(b["contentHash"])
    env.engine.configure(dict(baseAmount="2"))
    env.engine.sync_wallet()
    env.engine.enable("开启真实交易")
    env.engine.clock = lambda: NOW + 1
    env.engine.tick(env.feed.value, NOW + 1)
    drain(env.engine)
    packet = client.report(env.store, dict(startUs=NOW + 1, endUs=NOW + 2))
    profile = first(packet["instances"])
    origin = packet["bundles"][profile["contentHash"]]["provenance"]
    assert (
        origin == b["provenance"] and profile["strategyId"] == "T073_A5_NONE" and profile["baseAmount"] == "2"
    )
    assert packet["events"][0]["type"] == "LIVE_ENABLED" and packet["events"][0]["atUs"] == NOW
    assert packet["events"][0]["details"]["instanceId"] == profile["id"]
    assert first(packet["orders"])["instanceId"] == profile["id"]


def test_http_download_saved_without_bom_and_no_account_access(env, monkeypatch):
    placed(env)
    server = make_server(env.engine, port=0)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    opener = build_opener(ProxyHandler({}))
    try:
        with opener.open(base + "/api/state", timeout=4) as response:
            csrf = json.load(response)["csrf"]

        def post(token):
            req = Request(
                base + "/api/comparison/export",
                data=canonical(WINDOW),
                headers={"Content-Type": "application/json", "X-CSRF-Token": token},
            )
            with opener.open(req, timeout=4) as response:
                return json.load(response)

        with pytest.raises(HTTPError) as err:
            post("bad")
        assert err.value.code == 400
        monkeypatch.setattr(env.transport, "wallet", lambda: pytest.fail("wallet accessed"))
        monkeypatch.setattr(env.store, "read", lambda: pytest.fail("engine state accessed"))
        with env.store.write_batch():
            env.store.event("LIVE_PAUSED")
            result = post(csrf)
        data = result["content"].encode()
        f = result["localFile"]
        p = Path(f["path"])
        assert (
            p.name.endswith(".comparison.json")
            and p.read_bytes() == data
            and len(data) == f["byteLength"] > 100
        )
        assert data.startswith(b"{") and json.loads(data)["reportType"] == "clientComparison"
        assert all(e["type"] != "LIVE_PAUSED" for e in json.loads(data)["events"])
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()
