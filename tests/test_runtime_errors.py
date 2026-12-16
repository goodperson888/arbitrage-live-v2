from concurrent.futures import ThreadPoolExecutor
from threading import Thread
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler

import pytest

from arbitrage_live_v2 import audit_history, runtime_errors
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.server import make_server
from arbitrage_live_v2.store import Store
from conftest import START


def test_unexpected_error_is_grouped_persistent_and_private(tmp_path):
    directory = tmp_path / 'ledger'
    store = Store(directory)
    window = dict(startUs=START, endUs=START+audit_history.SLOT, view='errors')
    try:
        store.clock = lambda: START+12
        runtime_errors.capture(store, 'decision', Rejected('expected'))
        error = type('SENSITIVE_CLASS', (RuntimeError,), {'code': 'SENSITIVE', 'status': 503})('SENSITIVE')
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: runtime_errors.capture(store, 'decision', error), range(30)))
        store.clock = lambda: START+60_000_000
        runtime_errors.capture(store, 'decision', error)
        runtime_errors.capture(store, 'prepare', error)
        store.verify_events()
    finally:
        store.close()
    store = Store(directory)
    try:
        report = audit_history.report(store, window)
        assert report['count'] == 3 and 'SENSITIVE' not in str(report)
        events = report['slots'][0]['events']
        assert [e['records'] for e in events] == [30, 1, 1]
        assert len({e['fingerprint'] for e in events}) == 2
        assert all(e['httpStatus'] == 503 for e in events)
        assert audit_history.report(store, dict(window, view='order'))['count'] == 0
        store.clock = lambda: START+15*86400_000_000
        runtime_errors.capture(store, 'decision', error)
        assert audit_history.report(store, window)['count'] == 0
    finally:
        store.close()
    runtime_errors.capture(store, 'state', RuntimeError('database unavailable'))


def test_state_http_error_has_location_without_request_or_secret(env, monkeypatch):
    def broken():
        raise KeyError('SENSITIVE')
    monkeypatch.setattr(env.engine, 'state', broken)
    with make_server(env.engine, port=0) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            with pytest.raises(HTTPError) as err:
                build_opener(ProxyHandler({})).open(f'http://127.0.0.1:{server.server_port}/api/state?SENSITIVE', timeout=5)
            assert err.value.code == 500
            assert b'SENSITIVE' not in err.value.read()
        finally:
            server.shutdown()
            thread.join(5)
    row, = runtime_errors.latest(env.store)
    assert row['module'] == 'server' and row['line'] > 0 and row['errorType'] == 'KeyError'
    assert 'SENSITIVE' not in str(row) and env.transport.posts == 0
