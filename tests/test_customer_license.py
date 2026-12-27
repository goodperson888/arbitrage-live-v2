"""Offline customer execution and storage boundary, with ephemeral test material only."""

import json
from threading import Thread
from urllib.request import build_opener, ProxyHandler, Request
from urllib.error import HTTPError

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from arbitrage_live_v2.entitlement import License, enc, PACKAGE
from arbitrage_live_v2.engine import Engine
from arbitrage_live_v2.server import make_server
from arbitrage_live_v2.common import Rejected, canonical
from conftest import NOW, START, drain, fill, bundle


class Memory:
    def __init__(self):
        self.record = dict(device=enc(X25519PrivateKey.generate().private_bytes_raw()))

    def read(self):
        return self.record.copy()

    def write(self, code, high):
        self.record.update(code=code, high=high)


def customer(env, mode="martin11"):
    signing = Ed25519PrivateKey.generate()
    license = License(
        dict(strategyPublic=enc(signing.public_key().public_bytes_raw())), Memory(), lambda: NOW // 1000000
    )
    license.until, license.key = NOW // 1000000 + 30, AESGCM.generate_key(256)
    env.store.bundle_codec = env.engine.license = license
    raw = canonical(bundle(env.core, sizing=mode))
    body = b"fixtureNonce" + AESGCM(license.key).encrypt(b"fixtureNonce", raw, PACKAGE)
    data = PACKAGE + enc(body + signing.sign(PACKAGE + body)).encode()
    return license, raw, data


def setup(env, mode="martin11"):
    license, raw, data = customer(env, mode)
    key = env.engine.import_bundle(data)["contentHash"]
    iid = env.engine.activate(key)
    env.engine.configure(dict(baseAmount="2"))
    env.engine.sync_wallet()
    with pytest.raises(Rejected, match="收尾"):
        env.engine.enable("开启真实交易")
    env.engine.enable("开启真实交易", consent=True)
    return license, iid


def test_customer_http_and_ledger_reject_plaintext(env):
    license, raw, data = customer(env)
    server = make_server(env.engine, port=0)
    t = Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        base = "http://127.0.0.1:" + str(server.server_port)
        client = build_opener(ProxyHandler({}))

        def get():
            with client.open(base + "/api/state") as r:
                return json.load(r)

        token = get()["csrf"]

        def post(data):
            with client.open(
                Request(
                    base + "/api/import",
                    data=data,
                    headers={"Content-Type": "application/json", "X-CSRF-Token": token},
                )
            ) as r:
                return json.load(r)["result"]

        for bad in (raw, data[:-6] + b"abcd12"):
            with pytest.raises(HTTPError) as err:
                post(bad)
            assert err.value.code == 400
        safe = post(data)
        assert safe["strategy"]["id"] == json.loads(raw)["strategy"]["id"]
        env.engine.activate(safe["contentHash"])
        assert get()["bundles"] == [safe] and "definition" not in safe["strategy"]
        stored = env.store._decode(
            env.store.db.execute("select body from entities where kind='bundles'").fetchone()[0]
        )
        assert stored.pop("encrypted") == data.decode() and stored == safe
        license.cache.clear()
        assert env.store.read()["bundles"][safe["contentHash"]] == json.loads(raw)
    finally:
        server.shutdown()
        server.server_close()
        t.join()


def test_expiry_between_signature_and_post_stops_dispatch(env):
    license, iid = setup(env)
    prepare = env.transport.prepare

    def expire(order):
        result = prepare(order)
        license.high = license.until
        return result

    env.transport.prepare = expire
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    assert env.transport.prepares == 1 and env.transport.posts == 0
    assert not env.engine.state()["license"]["finishing"]
    assert env.store.read()["instances"][iid]["account"]["step"] == 0


@pytest.mark.parametrize(
    "mode,won,step,eligible",
    [
        ("martin11", False, 0, True),
        ("martin11", True, 2, False),
        ("martin11", False, 10, False),
        ("fixed", False, 0, False),
    ],
)
def test_only_confirmed_existing_cycle_can_finish(env, mode, won, step, eligible):
    license, iid = setup(env, mode)
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    oid = next(iter(env.store.read()["orders"]))
    license.high = license.until
    assert not env.engine.state()["license"]["finishing"]
    if mode == "martin11":
        env.engine.tick(env.feed.value, NOW + 1000000)
        assert env.engine.live_enabled and env.transport.posts == 1
    env.engine.apply_report(oid, dict(terminal=True, fills=[fill()], originalQuantity="2"))
    with env.store.transaction() as s:
        inst = s["instances"][iid]
        inst["account"]["step"] = step
        label = dict(
            winner="UP" if won else "DOWN",
            receivedUs=START + 301000000,
            source="CLOB tokens.winner",
            conditionId=env.feed.value["market"]["conditionId"],
        )
        env.engine._settle(s, {"fixture-market": label}, START + 360000000)
        assert license.allowed(s, inst, NOW) is eligible
        assert not license.allowed(s, inst, NOW, manual=True)
        assert s["positions"][oid]["status"] == "RESOLVED"
    with pytest.raises(Rejected):
        env.engine.activate(inst["contentHash"], new_instance=True)
    with pytest.raises(Rejected):
        env.engine.configure({"maxOrder": "20"})
    env.engine.pause()
    restarted = Engine(
        env.store,
        env.core,
        env.feed,
        transport=env.transport,
        allow_live=True,
        clock=lambda: NOW,
        license=license,
    )
    try:
        assert not restarted.live_enabled
        assert restarted.state()["license"]["finishing"] is eligible
        if eligible:
            assert restarted.state()["instances"][0]["account"]["step"] == 1
            with env.store.transaction() as s:
                inst = s["instances"][iid]
                s["accountIdentity"] = "different"
                assert not license.allowed(s, inst, NOW)
                s["accountIdentity"] = None
                restarted._finish(s, inst, inst["account"], "gap", NOW)
                assert not license.allowed(s, inst, NOW)
    finally:
        restarted.close()


@pytest.mark.parametrize("unknown", [True, False])
def test_no_new_round_from_unknown_or_rejection(env, unknown):
    license, iid = setup(env)
    env.transport.fail_submit = unknown
    env.transport.reject_submit = not unknown
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    license.high = license.until
    env.engine.tick(env.feed.value, NOW + 1000000)
    assert not env.engine.live_enabled and env.transport.posts == 1
    assert not env.engine.state()["license"]["finishing"]
    assert env.store.read()["instances"][iid]["account"]["step"] == 0


def test_customer_projection_keeps_id_and_omits_thresholds(env):
    from arbitrage_live_v2.client_comparison import report

    license, iid = setup(env)
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    out = report(env.store, dict(startUs=START, endUs=START + 300000000))
    assert next(iter(out["instances"].values()))["strategyId"] == "HOST_TEST"
    assert "AV2E1." not in json.dumps(out)
    events = env.store.events(view="entry")
    assert "askMin" not in json.dumps(events) and "strategyChecks" not in json.dumps(events)
    assert license.finishing(env.store.read(), None) is False


def test_offline_expiry_is_persistent_even_after_clock_rollback(env):
    license, raw, data = customer(env)
    license.checkpoint(license.until * 1000000)
    assert not license.valid(NOW)
    assert license.vault.read()["high"] == license.until
    with pytest.raises(Rejected):
        env.engine.import_bundle(data)
