import json
from threading import Thread
from urllib.request import build_opener, ProxyHandler

import pytest
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.order_ledger import query
from arbitrage_live_v2.server import make_server
from conftest import NOW, fill, placed, snapshot


def populate(store):
    with store.transaction() as s:
        for i in range(125):
            key = f'order-{i:03d}'
            created = NOW + i * 60_000_000
            row = dict(id=key, instanceId='fixture', market=snapshot()['market'], side='UP',
                       createdUs=created, budget='1.05', confirmedCost='0', confirmedQuantity='0',
                       status='REJECTED', manualTest=i == 0, reserve='0', rejectionReference='NO_EXPORT')
            if i in (0, 1, 124):
                row.update(status='FILLED', confirmedCost='1.02', confirmedQuantity='2')
                p = dict(id=key, orderId=key, quantity='2', cost='1.02', fee='0.02', status='OPEN')
                if i < 2:
                    p.update(status='RESOLVED', won=i == 0, pnl='0.98' if i == 0 else '-1.02',
                             resolvedUs=created+310_000_000)
                if i == 0:
                    for n in (1, 2):
                        store.event('FILL_CONFIRMED', orderId=key, at_us=created+n)
                elif i == 1:
                    row.update(comparisonEvidence=dict(firstConfirmedObservedUs=created+5))
                else:
                    p['openedUs'] = created+10
                    row.update(status='PARTIAL', reserve='0.03')
                s['positions'][key] = p
            s['orders'][key] = row


def test_history_across_working_sets_and_first_fill(env):
    populate(env.store)
    path = env.store.path
    assert len(env.store.read()['orders']) == 100
    data = query(path, dict(page=7))
    assert data['pages'] == 7 and len(data['items']) == 5
    assert data['stats'] == dict(orders=125, filled=3, resolved=2, wins=1, open=1, pending=1, zero=122,
                                 cost='3.06', fee='0.06', pnl='-0.04')
    assert 'NO_EXPORT' not in json.dumps(data)
    assert data['items'][-1]['openedUs'] == NOW+1
    assert data['items'][-2]['openedUs'] == NOW+60_000_005
    assert query(path, dict(basis='opened', startUs=NOW+1, endUs=NOW+60_000_005))['stats']['pnl'] == '0.98'
    assert query(path, dict(basis='resolved', startUs=NOW+310_000_000, source='strategy'))['stats']['pnl'] == '-1.02'
    assert query(path, dict(source='manual', status='zero'))['stats']['orders'] == 0
    assert query(path, dict(status='pending'))['stats']['open'] == 1
    assert query(path, dict(status='open'))['stats']['pnl'] == '0'
    assert query(path, dict(status='zero', page=99, size=50))['page'] == 3
    assert query(path, dict(status='filled'))['stats']['orders'] == 3
    env.store.verify_events()


def test_new_position_keeps_first_confirmed_time(env):
    _, key = placed(env)
    env.engine.clock = lambda: NOW+1
    env.engine.apply_report(key, dict(terminal=False, fills=[fill()]))
    env.engine.clock = lambda: NOW+7
    env.engine.apply_report(key, dict(terminal=False, fills=[fill(), fill('second', '1')]))
    data = query(env.store.path, dict(basis='opened'))
    assert data['items'][0]['openedUs'] == NOW+1
    assert data['stats']['filled'] == 1
    assert data['items'][0]['position']['quantity'] == '3'


@pytest.mark.parametrize('bad', [{'status':'odd'}, {'basis':'sent'}, {'size':'5000'}, {'startUs':'no'},
                                 {'page':'0'}, {'startUs':'100','endUs':'100'}, {'source':'other'}])
def test_invalid_query(env, bad):
    with pytest.raises(Rejected):
        query(env.store.path, bad)


def test_order_ledger_http_uses_committed_snapshot(env):
    populate(env.store)
    server = make_server(env.engine, port=0)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f'http://127.0.0.1:{server.server_port}/api/order-ledger?basis=resolved&source=manual'
        with env.store.transaction():
            with build_opener(ProxyHandler({})).open(url, timeout=2) as response:
                data = json.load(response)
                assert data['stats']['pnl'] == '0.98' and data['stats']['orders'] == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
