import json
from datetime import datetime
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from arbitrage_live_v2.audit_history import SLOT, report
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.server import make_server
from arbitrage_live_v2.store import Store

START = int(datetime.fromisoformat('2026-12-15T04:00:00+08:00').timestamp()) * 1_000_000
WINDOW = dict(startUs=START, endUs=START + 3 * SLOT)


def test_legacy_rejection_and_untrusted_review_fields(env):
    from arbitrage_live_v2 import review_diagnostics
    with env.store.transaction():
        env.store.event('ORDER_RECONCILE_STATUS', at_us=START, code='review_failed',
                        message='RequestRejectedError；详情未写入日志，请检查连接和配置')
        env.store.event('ORDER_RECONCILE_STATUS', at_us=START+1, code='fee_review_failed',
                        message='SENSITIVE', stage='SENSITIVE', failureCode='SENSITIVE', httpStatus=999,
                        errorType='SENSITIVE', orderId='SENSITIVE')
    events = report(env.store, WINDOW)['slots'][0]['events']
    assert 'RequestRejectedError' in events[0]['message'] and '拒单' not in events[0]['message']
    assert 'httpStatus' not in events[1] and 'stage' not in events[1]
    assert 'SENSITIVE' not in str([events, review_diagnostics.recent(env.store)])


def test_old_ledger_range_across_many_pages_and_prior_control(tmp_path):
    directory = tmp_path / '旧账本 #1'
    store = Store(directory)
    with store.transaction():
        store.event('LIVE_ENABLED', at_us=START-20)
        store.event('LIVE_CLOCK_SUSPENDED', at_us=START-10)
        for n in range(1200):
            store.event('WALLET_RECONCILED', at_us=START+n, amount='private')
            store.event('ENTRY_CHECK', at_us=START+n, code='clock', mode='live', samples=n+1)
        store.event('LIVE_CLOCK_RESUMED', at_us=START+SLOT)
        store.event('PROBE_SEEN', at_us=START+SLOT)
        store.event('ATTEMPT', at_us=START+SLOT, mode='live', side='UP')
        store.event('SEND_GATE_REJECTED', at_us=START+SLOT, reasons=['盘口深度不足'])
        store.event('ORDER_UNKNOWN', at_us=WINDOW['endUs'])
    store.db.execute('DROP INDEX event_time')
    store.db.execute('DROP INDEX event_kind_time')
    store.close()
    store = Store(directory)
    try:
        full = report(store, WINDOW)
        assert full['start'] == '2026-12-15 04:00:00' and full['count'] == 1204
        assert full['previousControl']['type'] == 'LIVE_CLOCK_SUSPENDED'
        first, second, empty = full['slots']
        assert first['checks'] == first['events'][0]['records'] == 1200 and len(first['events']) == 1
        assert second['events'][0]['type'] == 'LIVE_CLOCK_RESUMED'
        assert '发送前复查拦截' in second['highlight'] and '深度' in second['highlight']
        assert empty['count'] == 0 and empty['highlight'] == '无匹配记录'
        assert report(store, dict(WINDOW, view='entry'))['count'] == 1202
        assert report(store, dict(WINDOW, view='order'))['count'] == 1
        assert report(store, dict(WINDOW, view='control'))['count'] == 1
        store.verify_events()
    finally:
        store.close()


def test_24_hour_report_separates_warning_observe_unknown_and_actual_rejection(env):
    with env.store.transaction():
        env.store.event('ENTRY_CHECK', at_us=START, code='probe', mode='observe', level=1,
                        preflight=[dict(side='UP', allowed=True, minimumWarning=True, shares='1.9')])
        env.store.event('OBSERVED_INTENT', at_us=START+1)
        env.store.event('ORDER_ACK', at_us=START+SLOT, status='REJECTED', rejectionCode='fok_not_filled')
        env.store.event('ORDER_UNKNOWN', at_us=START+2*SLOT)
        env.store.event('DATA_GAP', at_us=START+3*SLOT, cause='tick_delay')
        env.store.event('LIVE_STOPPED', at_us=START+4*SLOT, code='unknown_order')
    slots = report(env.store, dict(WINDOW, endUs=START+288*SLOT))['slots']
    assert len(slots) == 288 and slots[0]['modes'] == ['observe']
    assert slots[0]['events'][0]['preflight'][0]['minimumWarning']
    assert '观察到机会' in slots[0]['highlight']
    assert 'FOK' in slots[1]['highlight'] and '结果未知' in slots[2]['highlight']
    assert '判断间隔' in slots[3]['highlight'] and '订单结果不确定' in slots[4]['highlight']
    assert report(env.store, dict(WINDOW, endUs=START+288*SLOT, view='feed'))['count'] == 1


@pytest.mark.parametrize('bad', [dict(startUs=True), dict(endUs=START), dict(startUs=-1),
                                 dict(endUs=START+288*SLOT+1), dict(view='raw'), dict(view=[])])
def test_invalid_history_requests_fail_closed(env, bad):
    with pytest.raises(Rejected):
        report(env.store, dict(WINDOW, **bad))


def test_read_only_snapshot_while_writer_busy_and_uncommitted(env):
    with env.store.transaction():
        env.store.event('ORDER_SUBMITTING', at_us=START)
        assert report(env.store, WINDOW)['count'] == 0
    assert report(env.store, WINDOW)['count'] == 1


def test_http_history_redaction_preview_export_and_open(env, monkeypatch):
    secret = 'fixture_private_credential'
    with env.store.transaction():
        env.store.event('ENTRY_CHECK', at_us=START, code='signal', mode='live', level=2, budget='2',
                        metrics={'共享核心距离分数': 0.83, 'ATR': secret, secret: secret},
                        strategyChecks={'signal': 'unmet', secret: 'waiting'}, reason=secret,
                        preflight=[dict(side='UP', shares=secret, principal='2', allowed=True, message=secret)])
        env.store.event('ORDER_INTENT', at_us=START+1, order=dict(wallet=secret, signature=secret))
        env.store.event('ORDER_ACK', at_us=START+2, remoteId=secret, reason=secret, status='REJECTED',
                        rejectionCode='market_buy_minimum', venueMessage=secret)
        env.store.event('ENTRY_CHECK', at_us=START+3, code=[secret], side=secret, mode=secret)
    server = make_server(env.engine, port=0)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    opener = build_opener(ProxyHandler({}))
    opened = []
    monkeypatch.setattr('arbitrage_live_v2.diagnostic_files.open_text_file', opened.append)
    try:
        with opener.open(base+'/api/state', timeout=3) as response:
            csrf = json.load(response)['csrf']

        def post(action, token=csrf):
            req = Request(base+'/api/audit/'+action, data=json.dumps(WINDOW).encode(),
                          headers={'Content-Type': 'application/json', 'X-CSRF-Token': token})
            with opener.open(req, timeout=5) as response:
                return json.load(response)

        with pytest.raises(HTTPError) as error:
            post('export', 'wrong')
        assert error.value.code == 400
        monkeypatch.setattr(env.transport, 'wallet', lambda: pytest.fail('account accessed'))
        monkeypatch.setattr(env.store, 'read', lambda: pytest.fail('account ledger accessed'))
        preview = post('query')
        value = post('export')
        path = Path(value['localFile']['path'])
        assert path.stat().st_size == value['localFile']['byteLength'] > 500
        assert json.loads(path.read_text('utf-8-sig')) == preview == value['result']
        assert secret not in json.dumps(preview)
        first = preview['slots'][0]['events'][0]
        assert first['metrics'] == {'共享核心距离分数': '0.83'} and first['unmet'] == ['方向信号']
        assert '本金低于' in preview['slots'][0]['highlight']
        post('open')
        assert opened == [path] and env.transport.posts == 0
        path.write_text('tampered')
        with pytest.raises(HTTPError):
            post('open')
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_specific_old_atr_cause_and_no_free_text_interpolation(env):
    with env.store.transaction():
        for n, reason in enumerate(('等待ATR距离阈值', '等待ATR距离阈值 secret')):
            env.store.event('ENTRY_CHECK', at_us=START+n, code='signal', reason=reason)
    rows = report(env.store, WINDOW)['slots'][0]['events']
    assert rows[0]['message'] == '等待ATR距离阈值' and 'secret' not in rows[1]['message']


def test_old_clock_stop_uses_only_next_matching_anchor_and_no_raw_fields(env):
    from arbitrage_live_v2.live_control import snapshot
    with env.store.transaction():
        for i in range(4):
            at = START + i * 10
            env.store.event('LIVE_STOPPED', at_us=at, code='clock_reanchored', policyVersion=2)
            if i == 0:
                env.store.event('JOB_ERROR', at_us=at)
            env.store.event('APPLICATION_CLOCK_ANCHORED', at_us=at + int(i == 1), returnedToObserve=i != 2,
                            previousGeneration=7, generation=8, anchorReason='correction', anchorDeltaUs=-2_123_456,
                            arbitrary='PRIVATE')
    window = dict(WINDOW, view='control')
    events = report(env.store, window)['slots'][0]['events']
    assert len(events) == 5
    assert all('anchorDeltaUs' not in e for e in events[:-1])
    stop = events[-1]
    assert stop['clockStopReason'] == 'large_step' and '-2.123456 秒' in stop['message']
    assert stop == report(env.store, dict(window, startUs=START+40))['previousControl']
    assert snapshot(env.store, False)['current']['message'] == stop['message']
    assert 'PRIVATE' not in str(events)
