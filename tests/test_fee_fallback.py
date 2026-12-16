"""Read-only CLOB fixture. Use real pinned parsers, never network credentials."""
from types import SimpleNamespace

import pytest
from polymarket.errors import RequestRejectedError

from arbitrage_live_v2 import diagnostics, fee_review
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.transport import VenueTransport
from arbitrage_live_v2.trade_reconciliation import settlement
from conftest import drain
from test_fee_review import WALLET, example


def fixture(env, case):
    price = '0.4799998464000492'
    key, _, _ = example(env, size='2.083334', price=price, winner='DOWN')
    with env.store.transaction() as s:
        order = s['orders'][key]
        order['tradeIds'] = [] if case == 'local_ids' else ['fixture']
        if case == 'receipt':
            order['tradeIds'].append('missing')
        if case == 'settlement':
            s['positions'][key]['pnl'] = '0'
    row = dict(id='fixture', market=order['market']['conditionId'], asset_id=order['tokenId'],
               owner='fixture', maker_address=WALLET, taker_order_id=order['remoteId'], side='BUY',
               trader_side='TAKER', price=price, size='2.083334', outcome='Up', status='CONFIRMED',
               fee_rate_bps='', bucket_index=0, transaction_hash='mock', maker_orders=[],
               match_time='1800000122', last_update='1800000122')
    calls = []
    rows = [row]
    if case == 'multiple':
        rows = [dict(row, size='1.041667', id=k) for k in ('fixture', 'second')]
        with env.store.transaction() as s:
            s['orders'][key]['tradeIds'].append('second')
            for item in rows:
                fill = settlement(SimpleNamespace(**item), order)
                s['fills'][order['remoteId'] + ':' + item['id']] = dict(fill, orderId=key)

    def get_json(path, params):
        calls.append((path, params))
        if path.startswith('/data/order/'):
            assert path == '/data/order/' + order['remoteId'] and not params
            if case in (401, 403, 429, 500, 404):
                raise RequestRejectedError('SENSITIVE_FIXTURE', status=case)
            if case == 'timeout':
                raise TimeoutError('SENSITIVE_FIXTURE')
            if case in ('normal', 'trade_404'):
                return dict(id=order['remoteId'], asset_id=row['asset_id'], market=row['market'],
                            maker_address=WALLET, owner='fixture', price='0.9', original_size='1.1111',
                            size_matched=row['size'], outcome='Up', side='BUY', order_type='FOK',
                            status='MATCHED', associate_trades=['fixture'], created_at=1800000122)
            return None
        assert path == '/data/trades'
        assert params['maker_address'] == WALLET
        if case == 'trade_404':
            raise RequestRejectedError('SENSITIVE_FIXTURE', status=404)
        data = [r.copy() for r in rows]
        cursor = 'LTE='
        if 'id' in params:
            data = [r for r in data if r['id'] == params['id']]
            if case == 'empty_id':
                data = []
        else:
            assert params['market'] == row['market'] and params['asset_id'] == row['asset_id']
            if case == 'loop':
                data = []
                cursor = 'MQ=='
            elif case == 'format':
                data[0].update(price=price+'00', size='2.08333400')
            elif case == 'page' and params.get('next_cursor') != 'MQ==':
                data = [dict(row, id='other', taker_order_id='0x'+'c'*64)]
                cursor = 'MQ=='
            elif case == 'empty_market':
                data = []
            elif case == 'duplicate':
                data.append(row.copy())
            elif case == 'extra':
                data.append(dict(row, id='extra'))
            elif case == 'market_timeout':
                raise TimeoutError('SENSITIVE_FIXTURE')
            elif case == 'disagree':
                data[0].update(price='0.47')
            elif case == 'changed':
                with env.store.transaction() as s:
                    s['walletEpoch'] += 1
        if case == 'wrong_wallet':
            data[0].update(maker_address='0x'+'2'*40)
        if case == 'wrong_order':
            data[0].update(taker_order_id='0x'+'c'*64)
        if case == 'unconfirmed':
            data[0].update(status='MATCHED')
        if case == 'different_fill':
            data[0].update(price='0.47')
        if case == 'different_tx':
            data[0].update(transaction_hash='other')
        return dict(data=data, next_cursor=cursor, limit=100, count=len(data))

    client = SimpleNamespace(_ctx=SimpleNamespace(secure_clob=SimpleNamespace(get_json=get_json)))
    venue = VenueTransport(client=client, environ={})
    env.engine.transport = venue
    venue.credential_status = lambda: {'fixture': True}
    venue.wallet = env.transport.wallet
    if case == 'expired':
        venue.wallet = lambda: dict(env.transport.wallet(), atUs=0)
    if case == 'negative':
        venue.wallet = lambda: dict(env.transport.wallet(), balance='-1')
    if case == 'missing':
        venue.wallet = lambda: dict(env.transport.wallet(), allowance=None)
    venue.open_orders = lambda: [dict(remoteId=order['remoteId'])] if case == 'open' else []
    venue.close = lambda: None
    info = env.engine.state()['orders'][0]['feeReview']
    return key, calls, dict(orderId=key, fingerprint=info['fingerprint'], confirmation=fee_review.CONFIRM)


@pytest.mark.parametrize('case', ['normal', 404, 'null', 'page', 'local_ids', 401, 403, 429, 500,
                                  'timeout', 'market_timeout', 'empty_id', 'empty_market', 'unconfirmed',
                                  'wrong_wallet', 'wrong_order', 'duplicate', 'extra', 'disagree', 'different_tx',
                                  'different_fill', 'changed', 'settlement', 'receipt', 'open', 'multiple',
                                  'loop', 'format', 'trade_404', 'expired', 'negative', 'missing'])
def test_legacy_fee_fallback(env, case):
    key, calls, data = fixture(env, case)
    before = env.store.read()
    fee_review.request(env.engine, data)
    drain(env.engine)
    state = env.store.read()
    order = state['orders'][key]
    note = order['reconciliation']
    ok = case in ('normal', 404, 'null', 'page', 'local_ids', 'multiple', 'format')
    assert (state['halted'] is None) == ok, note
    assert ('feeReviewed' in order) == ok
    assert order['status'] == 'FILLED' and not env.engine.live_enabled and env.transport.posts == 1
    assert calls and 'SENSITIVE_FIXTURE' not in str([note, env.store.events()])
    if case in (401, 403, 429, 500, 'timeout'):
        assert len(calls) == 1 and 'orderLookup' not in note
    elif case in ('normal', 'trade_404'):
        assert len(calls) == 2 and 'orderLookup' not in note
        if case == 'trade_404':
            assert note['stage'] == 'trade_id' and note['httpStatus'] == 404
    else:
        assert note['orderLookup'] == ('http_404' if case == 404 else 'empty_order')
        exported = diagnostics.report(env.engine)['recentReviews'][0]
        assert exported['orderLookup'] == note['orderLookup']
        if case in ('empty_id', 'empty_market', 'unconfirmed', 'open', 'duplicate', 'negative', 'missing'):
            assert exported['reviewCheck'] == note['reviewCheck'] and exported['message'] == note['message']
        if ok:
            assert len(calls) == (4 if case in ('page', 'multiple') else 3)
            with pytest.raises(Rejected):
                fee_review.request(env.engine, data)
    for field in ('positions', 'fills', 'instances', 'daily', 'cycles', 'pnl'):
        assert state[field] == before[field]
    env.store.verify_events()
