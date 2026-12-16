"""Temporary ledgers and Mock/SDK encoding only; no external connections."""

from copy import deepcopy
from decimal import Decimal as D
import json

import pytest

from arbitrage_live_v2 import entry_audit
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.diagnostics import report
from arbitrage_live_v2.transport import VenueTransport, definite_amount_rejection
from conftest import NOW, activate, drain, snapshot
from test_execution_options import advance, settle_jobs, start
from test_fok_step_audit import (
    audit_env as audit_env, crash_restart, fail_once, no_network as no_network, unchanged,
)
from test_transport import SDKStub, request


def test_wait_for_first_probe_is_audited_without_attempt_or_send(env):
    key = activate(env)
    for book in env.feed.value['books'].values():
        book['asks'] = [['.9', '10000']]
    env.engine.tick()
    events = env.store.events(view='entry')
    check = next(e['details'] for e in events if e['type'] == 'ENTRY_CHECK')
    assert check['code'] == 'probe' and check['mode'] == 'observe'
    assert '首个1U' in check['reason']
    assert check['budget'] == '2' and check['feeIncluded']
    assert not any(e['type'] == 'ATTEMPT' for e in events)
    assert not env.store.read()['instances'][key]['observer']['attempted']
    assert env.transport.prepares == env.transport.posts == 0


@pytest.mark.parametrize('policy', ['strict', 'venue'])
def test_minimum_evidence_has_actual_budget_principal_and_shares_without_changing_probe(env, policy):
    activate(env)
    env.engine.configure(dict(baseAmount='1', minOrderPolicy=policy, depthHeadroomEnabled=False))
    for book in env.feed.value['books'].values():
        book['minOrderSize'] = '5'
    env.engine.sync_wallet()
    env.engine.enable('开启真实交易')
    env.engine.tick()
    drain(env.engine)
    event = next(e['details'] for e in env.store.events(view='entry') if e['type'] == 'ENTRY_CHECK')
    assert event['minOrderPolicy'] == policy and event['budget'] == '1' and event['feeIncluded']
    assert event['preflightScope'] == 'candidate_snapshot_not_proof_of_signal_or_submission'
    assert env.store.read()['probes']  # Real minima never suppress the theoretical 1U probe.
    for candidate in event['preflight']:
        assert D(candidate['budget']) == 1 and D(candidate['principal']) < 1
        assert D(candidate['shares']) < D(candidate['minShares']) == 5
        assert candidate['minimumWarning'] == (policy == 'venue')
        assert candidate['allowed'] == (policy == 'venue')
    assert (event['code'] == 'minimum') == (policy == 'strict')
    assert env.transport.posts == int(policy == 'venue')


def test_candidate_failure_does_not_replace_actual_wait_reason(env):
    activate(env)
    with env.store.transaction() as s:
        inst = s['instances'][s['active']]
        inst['reason'] = '等待首个1U理论可成交探测'
        view = dict(candidates=[dict(side='UP', allowed=False,
                    message='FOK编码份额 1.9 小于CLOB最小 5 份',
                    details=dict(budget='1', principal='.95', shares='1.9', rules=dict(minShares='5')))])
        evidence = entry_audit.evidence(inst, view, D(1), 'observe')
    assert evidence['code'] == 'probe'
    assert evidence['preflight'][0]['code'] == 'minimum'
    assert entry_audit.code('合法tick限价内完整预算深度不足') == 'depth'
    inst['reason'] = '11档失败，账户已归档'
    inst['account'].update(step=11, failureStopped=True)
    stopped = entry_audit.evidence(inst, view, D(0), 'live')
    assert stopped['code'] == 'stopped' and stopped['level'] is None


def test_supplemental_explanation_failure_keeps_original_decision_and_account(env, monkeypatch):
    key = activate(env)
    with env.store.transaction() as s:
        inst = s['instances'][key]
        inst['reason'] = '等待首个1U可成交机会'
        before = deepcopy(inst['account'])
        monkeypatch.setattr(env.engine, '_execution_checks', lambda *a, **k: (_ for _ in ()).throw(ValueError()))
        env.engine._record_decision(s, inst, env.feed.snapshot(), NOW)
        assert inst['account'] == before and inst['lastDecision']['reason'] == inst['reason']
        assert env.store.events(1)[0]['details']['code'] == 'unavailable'
    assert env.transport.posts == env.transport.prepares == 0


def test_wait_evidence_is_bounded_and_changes_are_immediate(env):
    key = activate(env)
    with env.store.transaction() as s:
        inst = s['instances'][key]
        inst['reason'] = '等待首个1U理论可成交探测'
        original_account = deepcopy(inst['account'])
        snap = env.feed.snapshot()
        assert entry_audit.due(inst, snap, NOW, 'observe', 'one')[0]
        for i in range(1, 60):
            assert not entry_audit.due(inst, snap, NOW + i * 1_000_000, 'observe', 'one')[0]
        write, repeat = entry_audit.due(inst, snap, NOW + 60_000_000, 'observe', 'one')
        assert write and repeat == dict(sinceUs=NOW, samples=61, periodic=True)
        for field in ('reason', 'mode', 'session', 'market', 'config'):
            mode, session = 'observe', 'one'
            if field == 'reason':
                inst['reason'] = '等待市场真实费率'
            elif field == 'mode':
                mode = 'live'
            elif field == 'session':
                session = 'two'
            elif field == 'market':
                snap['market']['marketId'] = 'next'
            else:
                inst['configHash'] = 'new-config'
            assert entry_audit.due(inst, snap, NOW + 61_000_000, mode, session)[0]
        assert inst['account'] == original_account


@pytest.mark.parametrize('cause', ['tick_delay', 'market_skip', 'feed_recovered'])
def test_real_tick_records_gap_origin_and_preserves_no_gap_reset_chain(audit_env, cause):
    e = audit_env
    key, before = start(e, step=3)
    e.engine.pause()
    for book in e.feed.value['books'].values():
        book['asks'] = []
    e.engine.tick()
    if cause == 'tick_delay':
        e.now += 11_000_000
        e.feed.value = snapshot(now=e.now)
        e.engine.tick()
    elif cause == 'market_skip':
        e.now += 1_000_000
        e.feed.value = snapshot(now=e.now)
        e.feed.value['market'].update(marketId='skipped', startUs=NOW + 600_000_000)
        e.engine.tick()
    else:
        e.feed.value['feed']['timeSync']['status'] = 'unsynced'
        e.now += 1_000_000
        e.engine.tick()
        for _ in range(3):
            e.now += 4_000_000
            e.engine.tick()
        e.now += 1_000_000
        e.feed.value = snapshot(now=e.now)
        e.engine.tick()
    s, _ = unchanged(e, key, before)
    event = next(v for v in e.store.events(view='feed') if v['type'] == 'DATA_GAP')
    details = event['details']
    assert details['cause'] == cause and details['evidenceVersion'] == entry_audit.VERSION
    assert details['durationUs'] > 0
    if cause == 'feed_recovered':
        assert details['firstUnavailable']['clockStatus'] == 'unsynced'
        assert details['recovered']['clockStatus'] == 'synced'
        assert details['firstUnavailable']['books']['UP']['fresh']  # Clock alone can be unhealthy.
        assert not details['lastUnavailable']['books']['UP']['fresh']
        assert details['recovered']['books']['UP']['fresh']
    assert s['instances'][key]['account']['step'] == 3
    assert e.transport.posts == 0


def test_entry_filter_precedes_limit_pages_and_preserves_incremental_audit(env):
    with env.store.transaction():
        env.store.event('ORDER_ACK', status='REJECTED', reason='old rejection')
        older = env.store.events(1)[0]
        for _ in range(600):
            env.store.event('WALLET_RECONCILED')
            env.store.event('DATA_GAP', reason='old unspecific gap')
        env.store.event('ENTRY_CHECK', code='probe')
    first = env.store.events(1, view='entry')
    second = env.store.events(1, view='entry', before_seq=first[0]['seq'])
    assert second == [older]
    assert {v['type'] for v in env.store.events(50, view='wallet')} == {'WALLET_RECONCILED'}
    assert {v['type'] for v in env.store.events(50, view='feed')} == {'DATA_GAP'}
    assert len(env.store.events_after(older['seq'], limit=500)['items']) == 500
    with pytest.raises(Rejected):
        env.store.events(view="entry') OR 1=1 --")
    env.store.verify_events()


def test_anonymous_export_preserves_minimum_evidence_but_not_raw_identity_or_error(env, monkeypatch):
    secret = 'SYNTHETIC_PRIVATE_ID'
    with env.store.transaction():
        env.store.event('ENTRY_CHECK', code='minimum', mode='live', budget='1', reason=secret,
                        instanceId=secret, minOrderPolicy='strict', preflight=[dict(
                            side='UP', allowed=False, code='minimum', budget='1', principal='.96',
                            shares='1.92', minShares='5', minimumWarning=False, secret=secret)])
        env.store.event('DATA_GAP', reason=secret)
        env.store.event('ORDER_ACK', status='REJECTED', remoteId=secret, reason=secret,
                        rejectionCode='market_buy_minimum', rejectionEvidence=dict(
                            principal='.96', minimumPrincipal='1', secret=secret))
    with monkeypatch.context() as patch:
        patch.setattr(env.store, 'read', lambda: pytest.fail('must not read full financial state'))
        patch.setattr(env.transport, 'wallet', lambda: pytest.fail('must not request account'))
        result = report(env.engine)
    details = result['entryDecision']
    assert D(details['decisions'][0]['preflight'][0]['principal']) == D('.96')
    assert details['gaps'][0]['cause'] == 'legacy'
    assert details['executionResults'][0]['minimumPrincipal'] == '1'
    assert secret not in json.dumps(result)


@pytest.mark.parametrize('bad', [None, [], 'malformed', '1e1000000', 42, {'unexpected': 'shape'}])
def test_public_evidence_tolerates_malformed_nested_legacy_fields(env, bad):
    with env.store.transaction():
        env.store.event('ENTRY_CHECK', code=bad, preflight=bad, budget=bad)
        env.store.event('DATA_GAP', cause=bad, firstUnavailable=dict(books=bad))
        env.store.event('ORDER_ACK', reasons=bad, rejectionCode='market_buy_minimum', rejectionEvidence=bad)
    value = entry_audit.public_report(env.store)
    assert value['decisions'][0]['code'] == 'unavailable'
    assert value['gaps'][0]['cause'] == 'legacy'


def test_exact_venue_http400_amount_rejection_is_zero_fill_and_never_arms_fok_retry(audit_env):
    import httpx
    from arbitrage_live_v2 import fok_receipt
    from polymarket.errors import RequestRejectedError

    e = audit_env
    key, before = start(e, step=0)
    sdk = SDKStub()

    def reject(signed):
        e.transport.posts += 1
        message = 'invalid amount for a marketable BUY order ($0.96), min size: 1'
        fok_receipt.observe(httpx.Response(400, request=httpx.Request('POST', 'https://mock.invalid/order'),
                                           json={'error': message}))
        raise RequestRejectedError(message, status=400)

    sdk.post_order = reject
    venue = VenueTransport(client=sdk)

    def submit(order):
        venue.prepared[order['id']] = object()  # No signing key or external request.
        return venue.submit(order)

    e.transport.submit = submit
    try:
        e.engine.tick()
        settle_jobs(e)
        for _ in range(3):
            advance(e)
        s, _ = unchanged(e, key, before)
        order = next(iter(s['orders'].values()))
        assert order['status'] == 'REJECTED' and order['reserve'] == '0'
        assert order['rejectionCode'] == 'market_buy_minimum'
        assert order['rejectionEvidence']['principal'] == '0.96'
        assert not s['instances'][key].get('executionRetry')
        assert e.transport.posts == 1 and len(s['orders']) == 1
        assert e.engine.live_enabled
        ack = next(v for v in e.store.events(view='entry') if v['type'] == 'ORDER_ACK')
        assert ack['details']['rejectionEvidence'] == order['rejectionEvidence']
    finally:
        venue.close()


def test_minimum_without_http_capture_cannot_release():
    from polymarket.errors import RequestRejectedError

    sdk = SDKStub()
    error = RequestRejectedError('invalid amount for a marketable BUY order ($0.96), min size: 1', status=400)
    sdk.post_order = lambda _: (_ for _ in ()).throw(error)
    venue = VenueTransport(client=sdk)
    venue.prepared['local'] = object()
    with pytest.raises(Rejected, match='UNKNOWN') as rejected:
        venue.submit(dict(request(), remoteId=None))
    assert rejected.value.receipt['responses'] == 0 and rejected.value.receipt['httpStatus'] == 400


@pytest.mark.parametrize('status,message', [
    (500, 'invalid amount for a marketable BUY order ($0.96), min size: 1'),
    (400, 'invalid amount for a marketable BUY order ($1.20), min size: 1'),
    (400, 'invalid amount for a marketable BUY order ($0.96), min size: 0'),
    (400, 'invalid amount for a marketable BUY order ($0.96), min size: 1; order accepted'),
    (400, 'invalid amount for a marketable BUY order ($0.96), min size: 1 orderID=synthetic'),
    (400, 'minimum market buy amount is $1'),
])
def test_unproven_http_errors_remain_unknown(status, message):
    from polymarket.errors import RequestRejectedError

    error = RequestRejectedError(message, status=status)
    assert definite_amount_rejection(error) is None
    sdk = SDKStub()
    sdk.post_order = lambda _: (_ for _ in ()).throw(error)
    venue = VenueTransport(client=sdk)
    venue.prepared['local'] = object()
    try:
        with pytest.raises(Rejected, match='UNKNOWN'):
            venue.submit(request())
    finally:
        venue.close()


def test_text_alone_or_contradictory_machine_code_cannot_prove_zero_fill():
    from polymarket.errors import RequestRejectedError

    message = 'invalid amount for a marketable BUY order ($0.96), min size: 1'
    assert definite_amount_rejection(RuntimeError(message)) is None
    assert definite_amount_rejection(RequestRejectedError(message, status=400, code='unknown')) is None


def test_existing_unknown_with_old_amount_error_stays_frozen_after_restart(audit_env):
    e = audit_env
    key, before = start(e, step=3)
    order_id = fail_once(e, 'timeout')
    with e.store.transaction() as s:
        s['orders'][order_id]['reason'] = '平台HTTP拒绝，须按UNKNOWN核对；invalid amount for a marketable BUY order ($0.96), min size: 1'
    crash_restart(e)
    s, a = unchanged(e, key, before)
    assert not e.engine.live_enabled and s['orders'][order_id]['status'] == 'UNKNOWN'
    assert D(s['orders'][order_id]['reserve']) == 8 and a['pending']['orderId'] == order_id
    assert e.transport.posts == 1
