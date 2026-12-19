"""Exercise the SDK's real response handling against in-memory HTTP fixtures only."""
import json
from types import SimpleNamespace

import httpx
import pytest
from polymarket.clients._transport import SyncTransport
from polymarket._internal.actions.orders.post import parse_order_response

from arbitrage_live_v2 import audit_history, diagnostics, fok_receipt, recovery
from arbitrage_live_v2.common import Rejected, canonical
from arbitrage_live_v2.transport import VenueTransport
from conftest import NOW, START, activate, bundle, drain, snapshot, spec_for
from test_account_recovery import install_reader, money_unchanged

MSG = fok_receipt.MESSAGE
REFERENCE = '0x' + 'ba' * 32
WITH_ID = dict(error=MSG, orderID=REFERENCE)
STRUCTURED = dict(success=False, errorMsg=MSG, orderID='', status='', makingAmount='', takingAmount='')
POST_ONLY = dict(error='post-only mode: only post-only orders and cancels are allowed',
                 code='post_only_mode', retry_after_seconds=79)


def mock_submit(env, monkeypatch, status, body, *, headers=None):
    calls = []
    def respond(req):
        calls.append(req.url.path)
        if status is None:
            raise httpx.ReadTimeout('mock timeout')
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body, headers=headers)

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
    (400, WITH_ID, True), (200, WITH_ID, False), (503, WITH_ID, False),
    (400, dict(WITH_ID, status='matched'), False), (400, dict(WITH_ID, success=True), False),
    (400, dict(WITH_ID, tradeIDs=['t']), False), (400, dict(WITH_ID, takingAmount='1'), False),
    (400, dict(WITH_ID, orderID='0x'+'0'*64), False), (400, dict(WITH_ID, extra='unknown'), False),
    (400, {'error':MSG,'orderID':'x'}, False), (400, {'error':MSG,'tradeIDs':['x']}, False),
    (400, {'error':MSG,'code':'unexpected'}, False), (403, {'error':MSG}, False),
    (400, {'error':MSG+' extra'}, False), (503, {'error':MSG}, False),
    (503, dict(POST_ONLY, orderID=REFERENCE), False), (503, dict(POST_ONLY, tradeIDs=['t']), False),
    (503, dict(POST_ONLY, status='matched'), False), (503, dict(POST_ONLY, takingAmount='1'), False),
    (503, dict(POST_ONLY, retry_after_seconds=True), False), (503, dict(POST_ONLY, retry_after_seconds=-1), False),
    (503, dict(POST_ONLY, error='service unavailable'), False), (503, dict(POST_ONLY, code='not_known'), False),
    (400, POST_ONLY, False), (503, {'code':'post_only_mode'}, False),
    (200, dict(STRUCTURED, errorMsg=POST_ONLY['error']), False),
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
    assert REFERENCE not in str([history, env.engine.state(), env.store.events(), diagnostics.report(env.engine)])
    if definite and body == WITH_ID:
        assert order['rejectionReference'] == REFERENCE and not order.get('remoteId')
        assert order['receipt']['bytes'] == 161 and order['receipt']['reason'] == 'fok_with_id'
    depth = next(e['sendDepth'] for e in events if e['type']=='ORDER_SUBMITTING')
    assert float(depth['availableShares']) >= float(depth['quantity'])
    if definite:
        assert order['rejectionCode'] == 'fok_not_filled'
        ack = next(e for e in events if e['type']=='ORDER_ACK')
        assert ack['code']=='fok_not_filled' and ack['httpResponseUs'] >= 0
        assert diagnostics.report(env.engine)['entryDecision']['executionResults'][0]['code']=='fok_not_filled'
        if status == 400:
            assert ack['httpStatus']==400


@pytest.mark.parametrize('headers,delay', [(None,79), ({'Retry-After':'91'},91), ({'Retry-After':'5'},79)])
def test_post_only_503_keeps_live_and_blocks_all_buys_without_replaying(env, monkeypatch, headers, delay):
    calls = mock_submit(env, monkeypatch, 503, POST_ONLY, headers=headers)
    key = activate(env, sizing='martin11')
    env.engine.configure(dict(fokRetryEnabled=True))
    with env.store.transaction() as s:
        s['instances'][key]['account']['step'] = 2
    env.engine.sync_wallet()
    env.engine.enable('开启真实交易')
    env.engine.tick()
    drain(env.engine)
    state = env.store.read()
    order, = state['orders'].values()
    assert calls == ['/order'] and env.engine.live_enabled
    assert order['status'] == 'REJECTED' and order['reserve'] == '0'
    assert order['receipt']['body'] == POST_ONLY and order['receipt']['bytes'] == 122
    assert order['rejectionCode'] == 'post_only_mode'
    inst = state['instances'][key]
    assert not inst.get('executionRetry') and not inst['account']['pending'] and inst['account']['step'] == 2
    assert not state['fills'] and not state['positions'] and not state['cycles']
    end = NOW + delay * 1000000
    assert state['postOnlyUntilUs'] == end
    report = audit_history.report(env.store, dict(startUs=NOW-1,endUs=NOW+1,view='order'))
    event = next(e for e in report['slots'][0]['events'] if e['type']=='ORDER_ACK')
    result = diagnostics.report(env.engine)['entryDecision']['executionResults'][0]
    for data in (event, result):
        assert data['receipt'] == order['receipt'] and data['code'] == 'post_only_mode'
        assert data['waitSeconds'] == delay and data['httpStatus'] == 503
    for at in (end-1000000, end):
        env.transport.clock = env.engine.clock = lambda: at
        env.feed.value = snapshot(now=at)
        env.engine.sync_wallet()
        env.engine.tick()
        drain(env.engine)
        checks = env.engine.state()['readiness']['checks']
        assert any(c['id']=='post_only' for c in checks) == (at < end)
        assert calls == ['/order'] and len(env.store.read()['orders']) == 1
        if at < end:
            event = next(e for e in env.store.events() if e['type']=='ENTRY_CHECK' and e['atUs']==at)
            assert event['details']['code']=='post_only' and 'recoveryStage' not in event['details']
    env.engine.pause()
    assert not env.engine.live_enabled


@pytest.mark.parametrize('restart', [True, False])
@pytest.mark.parametrize('first_during_hold', [True, False])
def test_post_only_next_market_has_fresh_checks_and_no_replay(env, monkeypatch, restart, first_during_hold):
    from arbitrage_live_v2.engine import Engine
    from arbitrage_live_v2 import manual_test
    original_submit = env.transport.submit
    calls = mock_submit(env, monkeypatch, 503, dict(POST_ONLY, retry_after_seconds=230))
    key = activate(env, sizing='martin11', live=True)
    env.engine.tick()
    drain(env.engine)
    old, = env.store.read()['orders'].values()
    env.transport.submit = original_submit
    if restart:
        env.engine.close()
        env.engine = Engine(env.store, env.core, env.feed, transport=env.transport,
                            allow_live=True, clock=lambda: NOW)
        assert not env.engine.live_enabled
    for secs in [229, 230]:
        now = NOW + secs*1000000
        env.engine.clock = env.transport.clock = lambda: now
        snap = snapshot(now=now)
        if not first_during_hold and secs == 229:
            for book in snap['books'].values():
                book['asks'] = [['.60','10000']]
        snap['market'].update(marketId='second', startUs=START+300000000, endUs=START+600000000)
        snap['feed']['opens'][str(START+300000000)] = dict(price=100, receivedUs=START+300000000)
        env.feed.value = snap
        env.engine.sync_wallet()
        if restart and secs == 229:
            with pytest.raises(Rejected, match='暂时只允许挂单'):
                manual_test.preview(env.engine,dict(side='UP'))
            env.engine.enable('开启真实交易')
        env.engine.tick()
        drain(env.engine)
        assert env.engine.live_enabled and env.transport.posts == int(secs == 230 and not first_during_hold)
    if first_during_hold:
        assert '首个可成交机会已过去' in env.store.read()['instances'][key]['reason']
        return
    new, = [o for o in env.store.read()['orders'].values() if o['id'] != old['id']]
    assert new['market']['marketId']=='second' and old['budget']==new['budget'] and not new.get('retryOf')
    assert calls==['/order'] and env.store.read()['instances'][key]['account']['step']==0


def legacy(env, monkeypatch):
    key, instance, before, reader = install_reader(env, monkeypatch)
    with env.store.transaction() as s:
        order = s['orders'][key]
        order.pop('receiptPolicyVersion')
        order['reason'] = recovery.PREFIX+MSG
        for k in ('makerAmount','takerAmount'):
            order['prepared'][k]=order['execution'][k]
    return key, instance, before, reader


@pytest.mark.parametrize('conflict', [None, 'trades', 'opens', 'timeout', 'identity'])
def test_masked_503_v3_only_operator_can_release_after_matching_account_check(env, monkeypatch, conflict):
    key, instance, before, reader = legacy(env, monkeypatch)
    with env.store.transaction() as s:
        order = s['orders'][key]
        label = 'HTTP 状态或响应格式不符合拒单规则'
        order.update(receiptPolicyVersion=3, accountIdentity=recovery.order_identity(order),
                     reason=f'{label}，保持UNKNOWN，禁止自动重试',
                     receipt=dict(version=3, reason='unsupported', message=label, responses=1, format='json',
                                  httpStatus=503, bytes=122, otherFields=1,
                                  body=dict(code='[已隐藏]', error='[已隐藏] orders and [已隐藏]'),
                                  extra=[dict(field='[其他字段]', type='number')]))
    assert env.engine.state()['orders'][0]['legacyReview']['kind'] == 'masked_503'
    for delta in [dict(responses=2), dict(bytes=123), dict(version=4), dict(httpStatus=502), dict(extra=[])]:
        assert not recovery.legacy_candidate(s, dict(order, receipt=dict(order['receipt'], **delta)))
    for delta in [dict(pendingSettlementIds=['x']),dict(confirmedCost='1'),dict(remoteId='x'),dict(tradeIds=['x'])]:
        assert not recovery.legacy_candidate(s, dict(order, **delta))
    with pytest.raises(Rejected, match='本场结束'):
        env.engine.review_legacy_rejection(key, fok_receipt.POST_REVIEW)
    env.engine.clock = lambda: order['market']['endUs'] + 1
    env.engine.reconcile(key)
    drain(env.engine)
    money_unchanged(env, key, instance, before)
    with pytest.raises(Rejected, match='明确确认'):
        env.engine.review_legacy_rejection(key, fok_receipt.CONFIRMATION)
    if conflict == 'identity':
        monkeypatch.setattr(env.engine, '_identity', lambda: None)
        with pytest.raises(Rejected):
            env.engine.review_legacy_rejection(key, fok_receipt.POST_REVIEW)
    else:
        if conflict == 'timeout':
            reader.list_open_orders = lambda: (_ for _ in ()).throw(TimeoutError())
        elif conflict:
            getattr(reader, conflict).append(SimpleNamespace(market=order['market']['conditionId'], asset_id=order['tokenId']))
        env.engine.review_legacy_rejection(key, fok_receipt.POST_REVIEW)
        drain(env.engine)
    after = env.store.read()['orders'][key]
    assert after['status'] == ('UNKNOWN' if conflict else 'REJECTED')
    if not conflict:
        assert after['rejectionCode']=='legacy_503_reviewed' and after['receipt']==order['receipt']
        with pytest.raises(Rejected):
            env.engine.review_legacy_rejection(key, fok_receipt.POST_REVIEW)
    money_unchanged(env, key, instance, before, frozen=bool(conflict))
    env.store.verify_events()


@pytest.mark.parametrize('conflict', [None, 'trades', 'opens', 'timeout'])
def test_v2_redacted_rejection_needs_explicit_review_after_close(env, monkeypatch, conflict):
    key, instance, before, reader = legacy(env, monkeypatch)
    with env.store.transaction() as s:
        order = s['orders'][key]
        label = fok_receipt.LABELS['conflict']
        order.update(receiptPolicyVersion=2, accountIdentity=recovery.order_identity(order),
                     reason=f'FOK 未整单成交提示，{label}，保持UNKNOWN，禁止自动重试',
                     receipt=dict(version=2, reason='conflict', message=label, responses=1, format='json',
                                  httpStatus=400, bytes=161, otherFields=0, fokMessage=True,
                                  body=dict(error=MSG, orderID='[已隐藏]')))
    assert env.engine.state()['orders'][0]['legacyReview']['kind'] == 'fok_not_filled'
    for delta in [dict(responses=2), dict(bytes=162), dict(otherFields=1), dict(httpStatus=503),
                  dict(body=dict(orderID='[已隐藏]', error=MSG, status='matched'))]:
        assert not recovery.legacy_candidate(s, dict(order, receipt=dict(order['receipt'], **delta)))
    with pytest.raises(Rejected, match='本场结束'):
        env.engine.review_legacy_rejection(key, fok_receipt.CONFIRMATION)
    env.engine.clock = lambda: order['market']['endUs'] + 1
    with pytest.raises(Rejected, match='明确确认'):
        env.engine.review_legacy_rejection(key, '')
    if conflict == 'timeout':
        reader.list_open_orders = lambda: (_ for _ in ()).throw(TimeoutError())
    elif conflict:
        getattr(reader, conflict).append(SimpleNamespace(market=order['market']['conditionId'], asset_id=order['tokenId']))
    env.engine.review_legacy_rejection(key, fok_receipt.CONFIRMATION)
    drain(env.engine)
    after = env.store.read()['orders'][key]
    assert after['status'] == ('UNKNOWN' if conflict else 'REJECTED')
    money_unchanged(env, key, instance, before, frozen=bool(conflict))
    env.store.verify_events()


def test_identified_fok_rejection_keeps_monitoring_next_market_without_reenable(env, monkeypatch):
    original = env.transport.submit
    calls = mock_submit(env, monkeypatch, 400, WITH_ID)
    plan = bundle(env.core, spec_for(gapReset=False), sizing='martin11')
    env.engine.import_bundle(canonical(plan))
    instance = env.engine.activate(plan['contentHash'])
    env.engine.configure(dict(baseAmount='2'))
    env.engine.sync_wallet()
    env.engine.enable('开启真实交易')
    env.engine.tick()
    drain(env.engine)
    assert calls == ['/order'] and env.engine.live_enabled
    assert not env.store.read()['instances'][instance].get('executionRetry')
    env.transport.submit = original
    now = NOW + 300_000_000
    env.engine.clock = env.transport.clock = lambda: now
    env.feed.value = snapshot(now=now)
    env.feed.value['market'].update(marketId='fixture-next', startUs=START+300_000_000, endUs=START+600_000_000)
    env.feed.value['feed']['opens'][str(START+300_000_000)] = dict(price=100, receivedUs=START+300_000_000)
    env.engine.sync_wallet()
    env.engine.tick(env.feed.value, now)
    drain(env.engine)
    orders = sorted(env.store.read()['orders'].values(), key=lambda o: o['createdUs'])
    assert [o['status'] for o in orders] == ['REJECTED', 'ACKNOWLEDGED']
    assert orders[0]['budget'] == orders[1]['budget'] and orders[0]['cycleId'] == orders[1]['cycleId']


def test_fok_rejection_observes_changed_local_depth_without_extra_request(env, monkeypatch):
    calls = mock_submit(env, monkeypatch, 400, WITH_ID)
    submit = env.transport.submit
    def moved(order):
        book = env.feed.value['books'][order['side']]
        book.update(receivedUs=NOW+1000, sourceUs=NOW+1000, asks=[['.51', '80']])
        env.engine.clock = lambda: NOW+2000
        return submit(order)
    env.transport.submit = moved
    activate(env, live=True)
    env.engine.tick()
    drain(env.engine)
    assert calls == ['/order'] and env.engine.live_enabled
    report = audit_history.report(env.store, dict(startUs=NOW-1, endUs=NOW+3000, view='order'))
    ack = next(e for e in report['slots'][0]['events'] if e['type']=='ORDER_ACK')
    depth = ack['rejectionDepth']
    assert depth['status']=='updated' and depth['sendAgeUs']==0 and depth['responseAgeUs']==1000
    assert depth['beforeShares']=='10000' and depth['availableShares']=='0'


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


@pytest.mark.parametrize('status,body,reason,released', [
    (400, dict(error=MSG,orderID=''), 'http_400', True),
    (400, dict(error=MSG,orderID=None,tradeIDs=[],makingAmount='0.00'), 'http_400', True),
    (400, dict(error=MSG,code='FOK_ORDER_NOT_FILLED_ERROR',success=False), 'http_400', True),
    (200, dict(STRUCTURED,takingAmount='0.000000',makingAmount='0.00'), 'structured', True),
    (400, dict(error=MSG,orderID='private-remote-id'), 'conflict', False),
    (400, dict(error=MSG,code='unknown'), 'extra', False),
    (400, dict(error=MSG,details={'signature':'private-secret'},privateName='private-body'), 'extra', False),
    (400, dict(error=MSG,success=True), 'conflict', False),
    (400, dict(error=MSG,tradeIDs=['private-trade-id']), 'conflict', False),
    (400, dict(error=MSG,transactionsHashes=['private-hash']), 'conflict', False),
    (400, dict(error=MSG,makingAmount='1'), 'conflict', False),
    (200, dict(STRUCTURED,status='matched'), 'conflict', False),
    (200, dict(STRUCTURED,errorMsg='invalid nonce',takingAmount='1'), 'conflict', False),
    (200, dict(STRUCTURED,errorMsg='invalid nonce',orderID='private-x'), 'conflict', False),
    (200, dict(STRUCTURED,errorMsg='invalid nonce',tradeIDs=['private-trade']), 'conflict', False),
    (200, dict(STRUCTURED,errorMsg='invalid nonce',filled=True), 'other', False),
    (400, dict(error='private-secret private-address'), 'other', False),
    (400, dict(error='private-'+ 'x'*5000), 'oversize', False),
    (None, None, 'timeout', False),
])
def test_manual_receipt_archive(env,monkeypatch,status,body,reason,released):
    from test_manual_test import setup, send, manual
    instance=setup(env)
    env.feed.value['books']['DOWN'].update(asks=[['0.69','16757.704512']],minOrderSize='5')
    calls=mock_submit(env,monkeypatch,status,body)
    preview=manual.preview(env.engine,dict(side='DOWN',customCap='0.9'))
    key=send(env,dict(token=preview['token'],confirmation=manual.CONFIRM))
    state=env.store.read()
    order=state['orders'][key]
    assert order['receipt']['reason']==reason and calls==['/order']
    assert order['status']==('REJECTED' if released else 'UNKNOWN')
    assert order['reserve']==('0' if released else '1.08')
    assert order['execution']['shares']=='1.1111' and state['instances'][instance]['account']['step']==0
    assert not recovery.legacy_candidate(state,order) and not state['fills']
    record=next(e for e in env.store.events() if e['type'] in ('ORDER_ACK','ORDER_UNKNOWN'))
    history=audit_history.report(env.store,dict(startUs=record['atUs']-1,endUs=record['atUs']+1,view='order'))
    result=next(e for e in history['slots'][0]['events'] if e['type']==record['type'])
    ordinary=diagnostics.report(env.engine)['entryDecision']['executionResults'][0]
    assert result['receipt']==ordinary['receipt']==order['receipt']
    assert 'private-' not in json.dumps([env.store.events(),order,history,ordinary])
    if reason=='extra' and 'details' in body:
        assert result['receipt']['extra']==[{'field':'details','type':'object'},{'field':'[其他字段]','type':'string'}]
    env.store.verify_events()


def test_duplicate_keys_never_accepted_or_exported():
    req=httpx.Request('POST','https://mock.invalid/order')
    response=httpx.Response(400,headers={'content-type':'application/json'},request=req,
                            content=b'{"error":"private-value", "error":'+json.dumps(MSG).encode()+b'}')
    with fok_receipt.capture() as seen:
        fok_receipt.observe(response)
    assert fok_receipt.evidence(seen)['reason']=='invalid' and 'private-' not in str(seen)
    assert fok_receipt.evidence(seen+seen)['reason']=='multiple'


def old_manual(env, monkeypatch):
    from test_account_recovery import WALLET, Reader, CREDS
    from test_manual_test import setup, preview, send
    instance=setup(env)
    env.transport.fail_submit=True
    key=send(env,preview(env,'DOWN'))
    with env.store.transaction() as s:
        o=s['orders'][key]
        o.pop('receipt', None)
        o.update(reason=fok_receipt.OLD_AMBIGUOUS,receiptPolicyVersion=1,
                 accountIdentity=recovery.identity(WALLET,WALLET),
                 prepared=dict(maker=WALLET,signer=WALLET,makerAmount=o['execution']['makerAmount'],
                               takerAmount=o['execution']['takerAmount'],orderType='FOK'))
        end=o['market']['endUs']
    transport=VenueTransport(environ={},clock=lambda: end+1)
    env.engine.transport=transport
    env.engine.configure_credentials(CREDS)
    reader=Reader()
    monkeypatch.setattr(transport,'_reader',lambda:reader)
    return key,instance,reader,end


@pytest.mark.parametrize('conflict', ['trade','order','timeout','changed',None])
def test_028_manual_unknown_explicit_review(env,monkeypatch,conflict):
    key,instance,reader,end=old_manual(env,monkeypatch)
    before=env.store.read()['instances'][instance]
    assert env.engine.state()['orders'][0]['legacyReview']['kind']=='manual_v1'
    with pytest.raises(Rejected,match='本场结束'):
        env.engine.review_legacy_rejection(key,fok_receipt.REVIEW)
    env.engine.clock=lambda:end+1
    with pytest.raises(Rejected):
        env.engine.review_legacy_rejection(key,fok_receipt.CONFIRMATION)
    assert not reader.calls
    o=env.store.read()['orders'][key]
    if conflict in ('trade','order'):
        rows=reader.opens if conflict=='order' else reader.trades
        rows.append(SimpleNamespace(market=o['market']['conditionId'],asset_id=o['tokenId']))
    elif conflict=='timeout':
        reader.list_open_orders=lambda: (_ for _ in ()).throw(TimeoutError())
    elif conflict=='changed':
        original=reader.list_open_orders
        def changed():
            with env.store.transaction() as s:
                s['orders'][key]['tradeIds']=['changed']
            return original()
        reader.list_open_orders=changed
    env.engine.review_legacy_rejection(key,fok_receipt.REVIEW)
    drain(env.engine)
    state=env.store.read()
    after=state['orders'][key]
    assert after['status']==('UNKNOWN' if conflict else 'REJECTED')
    assert after['reserve']==(o['reserve'] if conflict else '0')
    assert state['instances'][instance]==before and env.transport.posts==1
    assert not env.engine.live_enabled and not state['cycles'] and not state['positions']
    if not conflict:
        assert after['rejectionCode']=='manual_v1_reviewed' and after['legacyRejectionReview']['operatorConfirmed']
    if conflict!='timeout':
        with pytest.raises(Rejected):
            env.engine.review_legacy_rejection(key,fok_receipt.REVIEW)
    env.store.verify_events()


def test_v1_only_nominates_matching_old_manual_submission(env,monkeypatch):
    key,_,_,_=old_manual(env,monkeypatch)
    s=env.store.read()
    o=s['orders'][key]
    for delta in [dict(receiptPolicyVersion=2),dict(receipt={}),dict(manualTest=False),dict(remoteId='x'),
                  dict(reason='TimeoutError'),dict(confirmedQuantity='1'),dict(integrityIssue=True),
                  dict(prepared=dict(o['prepared'],makerAmount='12')),dict(accountIdentity=None)]:
        assert recovery.legacy_candidate(s,dict(o,**delta)) is None


def test_fallback_keeps_only_safe_words_and_never_request_or_response_credentials():
    req=httpx.Request('POST','https://mock.invalid/order',headers={'authorization':'private-auth'},
                      json={'signature':'private-request'})
    response=httpx.Response(400,request=req,headers={'set-cookie':'private-cookie'},json={
        'error':'Invalid amount precision for private-token 0xabcdef', 'message':'balance private-data',
        'orderID':'0xprivate-id','requestId':'private-trace','data':{'secret':'private-secret'},
        'private-key':'private-body'})
    with fok_receipt.capture() as seen:
        fok_receipt.observe(response)
    record=fok_receipt.evidence(seen)
    assert record['body']['error']=='invalid amount precision for [已隐藏]'
    assert record['body']['orderID']=='[已隐藏]'
    assert fok_receipt.public(record)==record
    assert 'private-' not in str(seen) and 'abcdef' not in str(seen)


@pytest.mark.parametrize('media,content,field,expected', [
    ('text/plain', b'Bad gateway private-id', 'body', 'bad gateway [已隐藏]'),
    ('application/json', b'{"message": "upstream timeout private-data', 'hint', '[已隐藏] upstream timeout [已隐藏]'),
    ('application/json', b'{"errors":[{"message":"Insufficient allowance private-value"}]}',
     'hint', 'insufficient allowance [已隐藏]'),
    ('text/html', b'<html> Service unavailable private-secret </html>', 'hint', '[已隐藏] service unavailable [已隐藏]'),
])
def test_unrecognized_response_retains_safe_hints_only(media, content, field, expected):
    req = httpx.Request('POST', 'https://mock.invalid/order')
    with fok_receipt.capture() as seen:
        fok_receipt.observe(httpx.Response(502, headers={'content-type': media}, request=req, content=content))
    record = fok_receipt.evidence(seen)
    assert record[field] == expected and record['httpStatus'] == 502 and record['bytes'] == len(content)
    assert record['reason'] in ('invalid', 'unsupported') and fok_receipt.public(record) == record
    assert 'private-' not in str(seen)


def test_unchanged_book_keeps_rest_and_raw_evidence_without_a_second_request(env, monkeypatch):
    calls = mock_submit(env, monkeypatch, 400, WITH_ID)
    for book in env.feed.value['books'].values():
        book.update(freshnessSource='clob_rest_snapshot', rawSourceUs=NOW-8_230_000)
    activate(env, live=True)
    env.engine.tick()
    drain(env.engine)
    result = audit_history.report(env.store, dict(startUs=NOW-1, endUs=NOW+1000, view='order'))
    ack = next(e for e in result['slots'][0]['events'] if e['type']=='ORDER_ACK')
    depth = ack['rejectionDepth']
    assert depth['reason']=='unchanged' and depth['status']=='no_update'
    assert depth['send']==depth['response'] and depth['send']['source']=='clob_rest_snapshot'
    assert depth['send']['rawAgeUs']==8_230_000 and depth['send']['bestAsk']
    assert depth['beforeShares']=='10000' and 'availableShares' not in depth
    assert calls == ['/order'] and env.engine.live_enabled
