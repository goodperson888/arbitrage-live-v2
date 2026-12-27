from copy import deepcopy
from types import SimpleNamespace

import pytest

from arbitrage_live_v2.core import PortableCore
from arbitrage_live_v2.engine import Engine
from arbitrage_live_v2.store import Store

START = 1800000000 * 1000000
NOW = START + 122000000


def spec_for(mode="P", **changes):
    value = dict(
        id="HOST_TEST",
        name="宿主离线验收策略",
        mode=mode,
        minRemaining=30,
        maxRemaining=270,
        askMin=0.3,
        askMax=0.5,
        strictCap=False,
        lagMs=1000,
        timeframe=1,
        period=14,
        factor=3.0,
        emaMinutes=None,
        gapReset=True,
    )
    if mode in {"window", "engulfing"}:
        value.update(threshold=2 if mode == "window" else None, horizon=3, reverse=False)
    return dict(value, **changes)


def snapshot(spec=None, now=NOW):
    spec = spec or spec_for()
    market = dict(
        marketId="fixture-market",
        conditionId="0x" + "a" * 64,
        slug="btc-updown-5m-1800000000",
        question="BTC synthetic test market",
        startUs=START,
        endUs=START + 300000000,
        tokenByOutcome={"UP": "10001", "DOWN": "10002"},
    )
    books = {
        side: dict(minOrderSize="1", tickSize="0.01", asks=[[".40", "10000"]], sourceUs=now, receivedUs=now, clockUncertaintyUs=1000)
        for side in ("UP", "DOWN")
    }
    rows = {}
    for tf in (1, 5, 15):
        for period in (10, 14):
            for factor in (1.5, 2.0, 3.0):
                end = now // (tf * 60000000) * tf * 60000000
                rows[f"{tf}:{period}:{factor:g}"] = [
                    dict(
                        barEndUs=end,
                        receivedUs=end,
                        close=100.0,
                        atr=0.1,
                        direction="UP",
                        flip="UP",
                        timeframe=tf,
                    )
                ]
    n = spec.get("threshold") or 1
    five = {}
    for i in range(1, max(n + 2, 9)):
        at = START - i * 300000000
        five[str(at)] = dict(
            openUs=at,
            endUs=at + 300000000,
            receivedUs=at + 300000000,
            open=100.0,
            close=102.0 if i <= n else 98.0,
            high=104.0,
            low=96.0,
        )
    if spec["mode"] == "engulfing":
        five[str(START - 300000000)].update(open=98.0, close=102.0)
        five[str(START - 600000000)].update(open=101.0, close=99.0)
    return dict(
        market=market,
        books=books,
        feed=dict(
            timeSync=dict(status="synced", atUs=now, uncertaintyUs=1000),
            status="network",
            spot=dict(price=102.0, sourceUs=now, receivedUs=now),
            opens={str(START): dict(price=100.0, receivedUs=START)},
        ),
        data=dict(
            rows=rows,
            five=five,
            ema={
                str(tf): [dict(barEndUs=START, receivedUs=START, timeframe=tf, direction="UP")]
                for tf in (15, 60)
            },
        ),
        fee=dict(rate="0.07", exponent="1", tickSize="0.01", atUs=now),
        labels={},
        health={},
    )


class SnapshotFeed:
    def __init__(self):
        self.value = snapshot()

    def snapshot(self, now=None):
        return deepcopy(self.value)


class MockTransport:
    real = True  # Simulates the venue contract; no networking or credentials exist.
    connected = True

    def __init__(self):
        self.posts = 0
        self.prepares = 0
        self.fail_submit = False
        self.fail_prepare = False
        self.reject_submit = False
        self.report = dict(terminal=False, fills=[], originalQuantity="5")
        self.clock = lambda: NOW

    def wallet(self):
        return dict(balance="1000", allowance="1000", atUs=self.clock(), status="已核对")

    def open_orders(self):
        return []

    def prepare(self, order):
        self.prepares += 1
        if self.fail_prepare:
            raise RuntimeError("signature=DO_NOT_LOG_PRIVATE_KEY")
        return dict(fingerprint="b" * 64, salt="123", maker="fixture")

    def submit(self, order):
        self.posts += 1
        if self.fail_submit:
            raise TimeoutError("authorization=DO_NOT_LOG_PRIVATE_KEY")
        if self.reject_submit:
            return dict(rejected=True, code="not_enough_balance")
        return dict(remoteId="0x" + "b" * 64, tradeIds=["trade1"], status="matched")

    def reconcile(self, order):
        if not order.get("remoteId"):
            raise ValueError("unknown remote identity")
        return deepcopy(self.report)

    def cancel(self, order):
        return self.reconcile(order)


@pytest.fixture
def core():
    value = PortableCore()
    value.require()
    return value


@pytest.fixture
def env(tmp_path, core):
    store = Store(tmp_path / "ledger")
    feed, transport = SnapshotFeed(), MockTransport()
    engine = Engine(store, core, feed, transport=transport, allow_live=True, clock=lambda: NOW)
    value = SimpleNamespace(store=store, core=core, feed=feed, transport=transport, engine=engine)
    yield value
    engine.close()
    store.close()


def bundle(core, spec=None, sizing="fixed"):
    return core.bundle.build_bundle(
        spec or spec_for(),
        source="inventory",
        account_id="source-only",
        registry_fingerprint="a" * 64,
        definition_version="T087-v1",
        sizing=sizing,
    )


def activate(env, sizing="fixed", live=False):
    from arbitrage_live_v2.common import canonical

    value = bundle(env.core, sizing=sizing)
    env.engine.import_bundle(canonical(value))
    key = env.engine.activate(value["contentHash"])
    # Exercise the original user-saved hard limits in legacy lifecycle tests.
    env.engine.configure(dict(baseAmount="2", capitalMode="custom"))
    if live:
        env.engine.sync_wallet()
        env.engine.enable("开启真实交易")
    return key


def drain(engine):
    for future in list(engine.jobs.values()):
        future.result(timeout=5)


def placed(env, sizing="fixed"):
    key = activate(env, sizing=sizing, live=True)
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    orders = env.store.read()["orders"]
    assert len(orders) == 1
    return key, next(iter(orders))


def fill(fill_id="trade1", quantity="2", status="CONFIRMED"):
    from decimal import Decimal as D

    return dict(
        id=fill_id,
        status=status,
        quantity=quantity,
        price=".4",
        principal=str(D(quantity) * D(".4")),
        fee=str(D(quantity) * D(".0168")),
        transactionHash="0x" + "c" * 64,
    )
