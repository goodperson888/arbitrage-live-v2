from copy import deepcopy
from decimal import Decimal as D
import json
import threading
from types import SimpleNamespace as Obj

import pytest

from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.diagnostics import report
from arbitrage_live_v2.execution_timing import ExecutionTiming, summary
from arbitrage_live_v2.sdk_metadata import MetadataWarmup, TTL_US
from arbitrage_live_v2.transport import VenueTransport
from conftest import NOW, activate, drain, fill, placed, snapshot
from test_transport import SDKStub, request


def test_slow_wallet_does_not_block_send_and_straddling_balance_is_discarded(env, monkeypatch):
    activate(env, live=True)
    started, release = threading.Event(), threading.Event()
    wallet = env.transport.wallet

    def slow():
        started.set()
        assert release.wait(5)
        return wallet()

    monkeypatch.setattr(env.transport, "wallet", slow)
    try:
        env.engine.enqueue("wallet")
        assert started.wait(2)
        wallet_job = env.engine.jobs["wallet:wallet"]
        env.engine.tick(now=NOW)
        send = next(v for k, v in env.engine.jobs.items() if k.startswith("submit:"))
        send.result(timeout=2)
        assert env.transport.posts == 1 and not wallet_job.done()
        order = next(iter(env.store.read()["orders"].values()))
        assert order["status"] == "ACKNOWLEDGED"
        release.set()
        wallet_job.result(timeout=2)
        assert env.store.read()["wallet"]["atUs"] == 0
        assert "WALLET_SAMPLE_SUPERSEDED" in {x["type"] for x in env.store.events()}
    finally:
        release.set()
    env.engine.sync_wallet()
    assert env.store.read()["wallet"]["atUs"] == NOW


def test_public_metadata_request_cannot_block_sender_or_account_reads(env, monkeypatch):
    activate(env, live=True)
    started, release = threading.Event(), threading.Event()

    def warm(self, _):
        started.set()
        assert release.wait(5)

    monkeypatch.setattr(type(env.transport), "warm_market", warm, raising=False)
    try:
        env.engine.enqueue("prewarm")
        assert started.wait(2)
        background = env.engine.jobs["prewarm:wallet"]
        env.engine.enqueue("wallet")
        env.engine.jobs["wallet:wallet"].result(timeout=2)
        env.engine.tick(now=NOW)
        next(v for k, v in env.engine.jobs.items() if k.startswith("submit:")).result(timeout=2)
        assert env.transport.posts == 1 and not background.done()
    finally:
        release.set()


def test_identified_to_send_and_response_are_monotonic_not_display_or_fill_time(env, monkeypatch):
    value = [0]
    env.engine.timings = ExecutionTiming(monotonic_ns=lambda: value[0])
    prepare, submit = env.transport.prepare, env.transport.submit

    def sign(order):
        value[0] += 50_000_000
        return prepare(order)

    def post(order):
        value[0] += 100_000_000
        return submit(order)

    monkeypatch.setattr(env.transport, "prepare", sign)
    monkeypatch.setattr(env.transport, "submit", post)
    _, key = placed(env)
    timing = env.store.read()["orders"][key]["executionTiming"]
    assert timing["clock"] == "monotonic" and timing["outcome"] == "acknowledged"
    d = timing["durations"]
    assert d["queueUs"] == 0 and d["prepareUs"] == 50_000
    assert d["recognitionToSendUs"] == 50_000 and d["httpResponseUs"] == 100_000
    assert d["recognitionToResponseUs"] == 150_000
    assert not env.store.read()["fills"]  # HTTP response is never presented as a fill.
    assert env.engine.state()["execution"]["statistics"]["recognitionToSendUs"]["p95Us"] == 50_000


def test_slow_sender_still_rejects_expired_intent_without_post(env):
    activate(env, live=True)
    started, release = threading.Event(), threading.Event()

    def blocker():
        started.set()
        assert release.wait(5)

    env.engine.pool.submit(blocker)
    try:
        assert started.wait(2)
        env.engine.tick(now=NOW)
        env.engine.clock = lambda: NOW + 3_000_000
    finally:
        release.set()
    drain(env.engine)
    order = next(iter(env.store.read()["orders"].values()))
    assert order["status"] == "REJECTED" and env.transport.posts == 0
    assert order["executionTiming"]["outcome"] == "rejected"
    assert "httpResponseUs" not in order["executionTiming"]["durations"]


def test_balance_started_before_confirmed_fill_cannot_restore_old_cash_evidence(env, monkeypatch):
    _, key = placed(env)
    wallet = env.transport.wallet

    def old_sample():
        sample = wallet()
        env.engine.apply_report(key, dict(terminal=True, fills=[fill()], originalQuantity="2"))
        return sample

    monkeypatch.setattr(env.transport, "wallet", old_sample)
    env.engine.sync_wallet()
    assert env.store.read()["wallet"]["atUs"] == 0
    assert len(env.store.read()["fills"]) == 1


def test_public_latency_report_never_reads_ledger_or_exports_order_identity(env, monkeypatch):
    _, key = placed(env)
    monkeypatch.setattr(env.store, "read", lambda: pytest.fail("report read ledger"))
    monkeypatch.setattr(env.transport, "wallet", lambda: pytest.fail("report connected account"))
    value = report(env.engine)
    raw = json.dumps(value["execution"])
    assert value["execution"]["sampleScope"] == "current-process"
    assert value["execution"]["sampleCount"] == 1
    assert key not in raw and "fixture" not in raw and "10001" not in raw
    assert "budget" not in raw and "remoteId" not in raw


def test_persisted_history_does_not_fabricate_current_process_samples(env):
    placed(env)
    env.engine.timings = ExecutionTiming()
    assert env.engine.state()['execution']['sampleCount'] == 1
    assert report(env.engine)['execution']['sampleCount'] == 0


def test_older_open_position_order_does_not_replace_latest_measurement():
    def order(at, duration):
        return dict(createdUs=at, executionTiming=dict(schemaVersion=1, outcome='acknowledged',
                                                      durations=dict(recognitionToSendUs=duration)))
    result = summary([order(2, 200), order(3, 300), order(1, 100)])
    assert result['latest']['durations']['recognitionToSendUs'] == 300


def test_close_joins_all_lanes_and_rejects_new_jobs(env):
    before = {id(t) for t in threading.enumerate()}
    for pool in (env.engine.pool, env.engine.read_pool, env.engine.metadata_pool):
        pool.submit(lambda: None).result(timeout=2)
    env.engine.close()
    assert not [t for t in threading.enumerate() if id(t) not in before and t.name.startswith('v2-')]
    with pytest.raises(Rejected, match='退出'):
        env.engine.enqueue('wallet')


def metadata_fixture(monkeypatch, *, broken=None):
    from polymarket._internal.actions.orders import market_data
    from polymarket._internal.actions.orders.cache import SyncOrderMetadataCache
    info = market_data.MarketInfo(market_data.PlatformFeeInfo(D('.07'), D(1)), False,
                                 D('.01'), frozenset({'10001', '10002'}))
    calls = []

    def fetch(ctx, **kw):
        calls.append(kw)
        if broken:
            raise broken
        return info

    monkeypatch.setattr(market_data, "fetch_market_info_sync", fetch)
    client = Obj(_ctx=Obj(), close=lambda: calls.append('closed'))
    clock = [0]
    warmer = MetadataWarmup(lambda: client, clock=lambda: NOW, monotonic_ns=lambda: clock[0])
    native = Obj(_ctx=Obj(order_metadata=SyncOrderMetadataCache()))
    return warmer, native, clock, calls


def test_native_sdk_cache_warmup_is_public_bounded_and_no_send(monkeypatch):
    warmer, native, _, calls = metadata_fixture(monkeypatch)
    warmer.refresh(snapshot()['market'])
    assert warmer.seed(native, request())
    cache = native._ctx.order_metadata
    info = cache.resolve_market(native._ctx, token_id='10001')
    assert info.tick_size == D('.01') and calls == [dict(condition_id=snapshot()['market']['conditionId'])]
    warmer.close()
    assert calls[-1] == 'closed'


@pytest.mark.parametrize('change', ['expired', 'other-market', 'fee', 'tick', 'tokens'])
def test_prewarm_does_not_reuse_wrong_stale_or_conflicting_parameters(monkeypatch, change):
    warmer, native, clock, _ = metadata_fixture(monkeypatch)
    warmer.refresh(snapshot()['market'])
    order = deepcopy(request())
    if change == 'expired':
        clock[0] = TTL_US*1000 + 1
    elif change == 'other-market':
        order['market']['conditionId'] = '0x'+'b'*64
    elif change == 'tokens':
        order['market']['tokenByOutcome']['UP'] = '999'
    else:
        order['execution']['rules']['rate' if change == 'fee' else 'tickSize'] = '.1'
    if change in {'fee', 'tick'}:
        for _ in range(2):  # A conflicting cache cannot be silently reused as a cold cache.
            with pytest.raises(Rejected, match='不一致'):
                warmer.seed(native, order)
        assert warmer.snapshot(order['market'])['status'] == 'conflict'
        warmer.refresh(order['market'])
        assert warmer.seed(native, request())
    else:
        assert not warmer.seed(native, order)
    warmer.close()


def test_failed_warmup_exports_fixed_category_only_and_drops_cache(monkeypatch):
    warmer, native, _, _ = metadata_fixture(monkeypatch, broken=TimeoutError('API_SECRET=NEVER_EXPORT'))
    with pytest.raises(TimeoutError):
        warmer.refresh(snapshot()['market'])
    assert warmer.snapshot()['failureCode'] == 'timeout'
    assert 'NEVER_EXPORT' not in json.dumps(warmer.snapshot())
    assert not warmer.seed(native, request())


def test_send_and_account_queries_use_independent_sdk_contexts(monkeypatch):
    sender, reader = SDKStub(), SDKStub()
    source = {'ARB_V2_'+k: 'synthetic-only' for k in VenueTransport.CREDENTIALS}
    t = VenueTransport(environ=source)
    clients = iter([sender, reader])
    monkeypatch.setattr(t, '_new_client', lambda: next(clients))
    t.connect()
    assert t._reader() is reader and t.client is sender
    assert t._reader() is reader
    t.prepare(request())
    assert [c[0] for c in sender.calls] == ['sign'] and not reader.calls
    t.reconcile(request())
    assert t.client is not t.read_client
    t.close()
    assert sender.calls[-1][0] == reader.calls[-1][0] == 'close'


def test_real_pinned_sdk_uses_prewarmed_parameters_without_request_during_sign(monkeypatch):
    import httpx
    from polymarket import SecureClient
    calls = []
    configure = VenueTransport._configure_proxy

    def receive(req):
        calls.append((req.method, req.url.path))
        assert req.method == 'GET' and req.url.path.startswith('/clob-markets/')
        return httpx.Response(200, json=dict(fd=dict(r='.07', e='1'), mts='.01', nr=False,
                                           t=[dict(t='10001'), dict(t='10002')]))

    def proxy(self, client):
        configure(self, client)
        ctx = client._ctx
        ctx.clob._client.close()
        ctx.clob._client = httpx.Client(base_url='https://clob.polymarket.com', transport=httpx.MockTransport(receive))

    monkeypatch.setattr(VenueTransport, '_configure_proxy', proxy)
    monkeypatch.setattr(SecureClient, 'fetch_api_keys', lambda _: ('synthetic-only',))
    source = dict(ARB_V2_PRIVATE_KEY='0x'+'1'*64, ARB_V2_WALLET='0x'+'2'*40,
                  ARB_V2_API_KEY='synthetic-only', ARB_V2_API_SECRET='c3ludGhldGlj', ARB_V2_API_PASSPHRASE='test')
    t = VenueTransport(environ=source, clock=lambda: NOW)
    try:
        t.warm_market(snapshot()['market'])
        assert calls == [('GET', '/clob-markets/'+snapshot()['market']['conditionId'])]
        t.connect()
        before = list(calls)
        signed = t.prepare(request())
        assert signed['metadataWarmed'] is True and calls == before
        assert signed['orderType'] == 'FOK' and t.prepared['local'].order_type == 'FOK'
        assert 'signature' not in signed
    finally:
        t.close()


def test_feed_change_while_loading_final_transaction_blocks_post(env, monkeypatch):
    activate(env, live=True)
    read = env.store.read

    def load(**kwargs):
        state = read(**kwargs)
        if env.transport.prepares and not env.transport.posts:
            env.feed.value['books']['UP']['asks'] = [['.51', '10000']]
        return state

    monkeypatch.setattr(env.store, 'read', load)
    env.engine.tick(now=NOW)
    drain(env.engine)
    assert env.transport.prepares == 1 and not env.transport.posts
    assert any(e['type'] == 'SEND_GATE_REJECTED' for e in env.store.events())
    env.store.verify_events()
