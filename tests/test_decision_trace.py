import json
import zlib
from decimal import Decimal as D

import pytest

from arbitrage_live_v2 import decision_trace
from arbitrage_live_v2.audit_history import report
from arbitrage_live_v2.common import canonical
from conftest import START, NOW, activate, bundle, drain, snapshot, spec_for


def history(env):
    return report(env.store, dict(startUs=START, endUs=START+300_000_000))['slots'][0]['events']


def trace(env):
    return next(e['details']['decisionTrace'] for e in env.store.events() if e['type'] == 'ENTRY_CHECK')


def test_a5_rest_vs_late_ws_no_fill_keeps_full_depth_and_separates_probe(env):
    spec = spec_for('A5', id='T073_A5_NONE', strictCap=True)
    value = bundle(env.core, spec, 'martin11')
    env.engine.import_bundle(canonical(value))
    owner = env.engine.activate(value['contentHash'])
    snap = env.feed.value = snapshot(spec)
    snap['feed']['askReceipts'] = {'UP': dict(sourceUs=NOW-6_000_000, receivedUs=NOW-10)}
    book = snap['books']['UP']
    book.update(asks=[[str(D(i)/1000), '.01'] for i in range(460, 491)]+[['.50','50']],
                rawSourceUs=NOW-9_000_000, rawReceivedUs=NOW-50, freshnessSource='clob_rest_snapshot',
                verification=dict(receivedUs=NOW-50, tokenId='not-in-report'))
    env.engine.tick(snap, NOW)
    logged = trace(env)
    assert logged['instanceId'] == owner and logged['strategyId'] == spec['id']
    assert logged['stage'] == 'probe' and 'probeAtUs' not in logged
    assert logged['probeQuotePassed'] is False
    assert logged['sizing'] == 'martin11' and logged['mode'] == 'observe'
    assert logged['barEndUs'] == START+120_000_000 and D(logged['score']) > 1
    assert logged['marketStartUs'] == START and logged['atUs'] == NOW
    book_trace = logged['book']
    assert book_trace['state'] == 'in_range' and book_trace['bestAsk'] == '0.46'
    assert book_trace['cap'] == '0.49' and book_trace['levels'] == 31
    assert D(book_trace['availableShares']) == D('.31')
    assert book_trace['rawSourceUs'] == NOW-9_000_000 and book_trace['wsSourceUs'] == NOW-6_000_000
    assert book_trace['sourceUs'] == NOW and book_trace['verifiedUs'] == NOW-50
    row = next(e for e in history(env) if e['type'] == 'ENTRY_CHECK')
    assert row['decisionTrace'] == decision_trace.public(logged)
    assert all(v not in str(row) for v in (owner, 'not-in-report', value['definitionHash'], 'strategyId'))
    body, = env.store.db.execute('SELECT body FROM observations WHERE at_us=?', (NOW,)).fetchone()
    observed = json.loads(zlib.decompress(body))
    assert observed['decisionTrace'] == logged
    assert observed['books']['UP']['totalAskLevels'] == len(book['asks']) == 32
    assert len(observed['books']['UP']['asks']) == 20 and not env.transport.posts


@pytest.mark.parametrize('price,age,state', [('.29',0,'below_min'),('.51',0,'above_cap'),('.45',2_000_001,'stale')])
def test_no_probe_explains_price_and_freshness(env, price, age, state):
    activate(env)
    env.feed.value['books']['UP'].update(asks=[[price,'5']], sourceUs=NOW-age)
    env.engine.tick(now=NOW)
    assert trace(env)['book']['state'] == state
    assert not env.store.read()['probes']


def test_resize_and_real_mock_order_are_distinct(env):
    activate(env, live=True)
    env.feed.value['books']['UP']['asks'] = [['.40', '3']]
    env.engine.tick(now=NOW)
    x = trace(env)
    assert x['probeQuotePassed'] is True
    assert x['stage'] == 'resize' and x['probeAtUs'] == NOW and x['probeAllowed']
    assert not env.transport.posts and not env.store.read()['orders']


def test_live_stages_and_anonymous_timing(env):
    activate(env, live=True)
    env.engine.tick(now=NOW)
    drain(env.engine)
    x = trace(env)
    assert x['stage'] == 'intent' and x['mode'] == 'live' and x['sizing'] == 'fixed'
    ack = next(e for e in history(env) if e['type'] == 'ORDER_ACK')
    assert 0 <= ack['signReviewUs'] <= ack['recognitionToSendUs'] and env.transport.posts == 1


def test_trace_failure_cannot_suppress_order(env, monkeypatch):
    activate(env, live=True)
    monkeypatch.setattr(decision_trace, 'capture', lambda *args: 1/0)
    env.engine.tick(now=NOW)
    drain(env.engine)
    assert env.transport.posts == 1
    env.store.verify_events()


def test_no_unknown_strings_or_legacy_backfill():
    assert decision_trace.public(None) is None
    clean = decision_trace.public(dict(schemaVersion=1, atUs=NOW, side='hidden', stage='hidden',
        score='hidden', spot='NaN', book=dict(state=['hidden'], sourceUs='hidden', tokenId='hidden',
                                              availableShares='1E9999999', bestAsk='.35')))
    assert clean == dict(schemaVersion=1, atUs=NOW, book=dict(bestAsk='0.35'))
