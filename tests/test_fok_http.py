"""Exercise the SDK's real response handling against in-memory HTTP fixtures only."""
import json
from types import SimpleNamespace

import httpx
import pytest
from polymarket.clients._transport import SyncTransport
from polymarket._internal.actions.orders.post import parse_order_response

from arbitrage_live_v2 import audit_history, diagnostics, fok_receipt, recovery
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.transport import VenueTransport
from conftest import NOW, activate, drain
from test_account_recovery import install_reader, money_unchanged

MSG = fok_receipt.MESSAGE
STRUCTURED = dict(success=False, errorMsg=MSG, orderID='', status='', makingAmount='', takingAmount='')


def mock_submit(env, monkeypatch, status, body):
    calls = []
    def respond(req):
        calls.append(req.url.path)
        if status is None:
            raise httpx.ReadTimeout('mock timeout')
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    channel = SyncTransport(base_url='https://mock.invalid')
    def post(signed):
        return parse_order_response(channel.post_json('/order', json={}))
    client = SimpleNamespace(_ctx=SimpleNamespace(secure_clob=channel), post_order=post)
    venue = VenueTransport(environ={}, client=client)
    original = httpx.Client
    monkeypatch.setattr(httpx, 'Client', lambda **kw: original(transport=httpx.MockTransport(respond), **kw))
    venue._configure_proxy(client)
    def submit(order):
        venue.prepared[order['id']] = SimpleNamespace(order_type='FOK', side='BUY')
        try:
            return venue.submit(order)
        finally:
            channel.close()
    env.transport.submit = submit
    return calls


@pytest.mark.parametrize('status,body,definite', [
    (400, {'error':MSG}, True), (400, MSG, True), (200, STRUCTURED, True),
    (400, {'error':MSG,'orderID':'x'}, False), (400, {'error':MSG,'tradeIDs':['x']}, False),
    (400, {'error':MSG,'code':'unexpected'}, False), (403, {'error':MSG}, False),
    (400, {'error':MSG+' extra'}, False), (503, {'error':MSG}, False),
    (200, dict(STRUCTURED, takingAmount='1'), False), (200, dict(STRUCTURED,tradeIDs=['x']), False),
    (None, None, False)])
def test_fok_reply_applied_once_without_advancing(env, monkeypatch, status, body, definite):
    calls = mock_submit(env, monkeypatch, status, body)
    instance = activate(env, sizing='martin11')
    env.engine.configure(dict(fokRetryEnabled=True))
    env.engine.sync_wallet()
    env.engine.enable('开启真实交易')
    env.engine.tick()
    drain(env.engine)
    state = env.store.read()
    order, = state['orders'].values()
    inst = state['instances'][instance]
    assert calls == ['/order'] and inst['account']['step'] == 0 and not state['fills']
    assert order['status'] == ('REJECTED' if definite else 'UNKNOWN')
    assert bool(inst.get('executionRetry')) == definite
    assert env.engine.live_enabled == definite
    assert not recovery.legacy_candidate(state,order)
    assert order['reserve'] == ('0' if definite else order['budget'])
    assert bool(inst['account']['pending']) != definite
    history = audit_history.report(env.store, dict(startUs=NOW-1,endUs=NOW+1,view='order'))
    events = history['slots'][0]['events']
    depth = next(e['sendDepth'] for e in events if e['type']=='ORDER_SUBMITTING')
    assert float(depth['availableShares']) >= float(depth['quantity'])
    if definite:
        assert order['rejectionCode'] == 'fok_not_filled'
        ack = next(e for e in events if e['type']=='ORDER_ACK')
        assert ack['code']=='fok_not_filled' and ack['httpResponseUs'] >= 0
        assert diagnostics.report(env.engine)['entryDecision']['executionResults'][0]['code']=='fok_not_filled'
        if status == 400:
            assert ack['httpStatus']==400


def legacy(env, monkeypatch):
    key, instance, before, reader = install_reader(env, monkeypatch)
    with env.store.transaction() as s:
        order = s['orders'][key]
        order.pop('receiptPolicyVersion')
        order['reason'] = recovery.PREFIX+MSG
        for k in ('makerAmount','takerAmount'):
            order['prepared'][k]=order['execution'][k]
    return key, instance, before, reader


@pytest.mark.parametrize('conflict', ['trades','opens','timeout','during_check',None])
def test_fok_old_order_requires_separate_confirmation_and_clean_review(env, monkeypatch, conflict):
    key, instance, before, reader = legacy(env,monkeypatch)
    order = env.engine.state()['orders'][0]
    assert order['legacyReview']['kind']=='fok_not_filled'
    with pytest.raises(Rejected):
        env.engine.review_legacy_rejection(key,recovery.CONFIRMATION)
    assert not reader.calls
    if conflict in ('opens','trades'):
        getattr(reader,conflict).append(SimpleNamespace(market=order['market']['conditionId'],asset_id=order['tokenId']))
    elif conflict=='timeout':
        reader.list_open_orders=lambda: (_ for _ in ()).throw(TimeoutError())
    elif conflict=='during_check':
        original=reader.list_open_orders
        def changed():
            with env.store.transaction() as s:
                s['orders'][key]['tradeIds']=['new']
            return original()
        reader.list_open_orders=changed
    env.engine.review_legacy_rejection(key,fok_receipt.CONFIRMATION)
    drain(env.engine)
    after=env.store.read()['orders'][key]
    assert after['status']==('UNKNOWN' if conflict else 'REJECTED')
    money_unchanged(env,key,instance,before,frozen=bool(conflict))
    if not conflict:
        assert after['rejectionCode']=='legacy_fok_reviewed'
        with pytest.raises(Rejected):
            env.engine.review_legacy_rejection(key,fok_receipt.CONFIRMATION)
        assert not env.store.read()['instances'][instance].get('executionRetry')
    env.store.verify_events()


def test_history_compacts_only_repeated_checks_of_same_order_and_omits_raw_text(env):
    with env.store.transaction():
        env.store.event('ORDER_UNKNOWN',at_us=NOW,reason=recovery.PREFIX+MSG)
        for i,k in enumerate(['private-a','private-a','private-b']):
            env.store.event('ORDER_RECONCILE_STATUS',at_us=NOW+i+1,orderId=k,status='waiting',
                            code='remote_id_required',message='private-details')
    data=audit_history.report(env.store,dict(startUs=NOW-1,endUs=NOW+100,view='order'))
    events=data['slots'][0]['events']
    assert events[0]['code']=='legacy_fok' and events[1]['records']==2 and len(events)==3
    assert data['count']==4 and 'private-' not in json.dumps(data)
