"""Read-only committed-event diagnostics, with no network or order side effects."""
from copy import deepcopy
from decimal import Decimal as D
import hashlib
import json
from pathlib import Path

import pytest

from arbitrage_live_v2.execution_diagnostics import V2ExecutionDiagnostics, shadow
from arbitrage_live_v2.marketdata import Feed
from conftest import NOW, START, placed, fill, snapshot


def diagnostics(env):
    value = env.engine.execution_diagnostics
    assert value is not None, env.engine.diagnostic_error
    # Tests control the reader deterministically; the observer still writes on its own thread.
    value.stop.set()
    value.thread.join(timeout=3)
    return value


def test_real_fill_matches_fee_inclusive_ledger_unknown_is_not_zero_and_restart_is_idempotent(env):
    diag = diagnostics(env)
    instance, key = placed(env)
    env.engine.apply_report(key, dict(terminal=False, fills=[fill()], originalQuantity='5'))
    assert diag.poll()
    result = diag.observer.query(source='v2', account=instance)
    item = result['items'][0]
    assert result['total'] == 1 and item['status'] == 'filled'
    assert D(item['quantity']) == 2 and D(item['cost']) == D(fill()['principal'])+D(fill()['fee'])
    assert item['exchangeExecutionUs'] is None and item['timeBasis'] == 'confirmation_observed'
    assert item['shadowStatus'] == 'would_fill_snapshot'
    # A second unique confirmed partial fill adds once; replaying it adds nothing.
    later = dict(fill(), id='trade2', quantity='1', principal='.4', fee='.005')
    env.engine.apply_report(key, dict(terminal=True, fills=[fill(), later], originalQuantity='3'))
    env.engine.apply_report(key, dict(terminal=True, fills=[fill(), later], originalQuantity='3'))
    snap = deepcopy(env.feed.value)
    snap['labels'] = {snap['market']['marketId']: dict(winner='UP', receivedUs=START+301_000_000,
        source='CLOB tokens.winner', conditionId=snap['market']['conditionId'])}
    env.engine.tick(snap, START+360_000_000)
    diag.poll()
    result = diag.observer.query(source='v2', account=instance)
    c = result['groups'][0]['counts']
    assert D(result['items'][0]['quantity']) == 3
    position = env.store.read()['positions'][key]
    assert D(c['netPnl']) == D(position['quantity'])-D(position['cost'])
    assert c['opportunities'] == c['filledSettled'] == 1
    # Rewind only the new diagnostic cursor, simulating a crash before its checkpoint.
    diag.cursor = 0
    diag.poll()
    assert diag.observer.query(account=instance)['groups'][0]['counts'] == c
    assert env.transport.posts == 1
    env.store.verify_events()


def test_committed_reader_does_not_observe_rolled_back_events_or_scan_old_records(env):
    diag = diagnostics(env)
    start = diag.cursor
    with pytest.raises(RuntimeError):
        with env.store.transaction():
            env.store.event('ORDER_UNKNOWN', at_us=NOW, orderId='not-committed')
            assert diag.poll() == 0
            raise RuntimeError('rollback')
    assert diag.cursor == start and diag.poll() == 0
    # A separate diagnostic directory starts at max seq, not at historical seq 0.
    diag.close()
    fresh = V2ExecutionDiagnostics(env.store, start=False)
    try:
        assert fresh.cursor == start and fresh.poll() == 0
    finally:
        fresh.close()


def test_unknown_does_not_become_explicit_no_fill(env):
    diag = diagnostics(env)
    env.transport.fail_submit = True
    instance, key = placed(env)
    diag.poll()
    result = diag.observer.query(account=instance)
    assert result['items'][0]['status'] == 'unknown'
    c = result['groups'][0]['counts']
    assert c['noFillOpportunities'] == c['filledOpportunities'] == 0
    assert env.store.read()['orders'][key]['status'] == 'UNKNOWN'


def test_local_signing_rejection_is_visible_but_not_a_platform_zero_fill(env):
    diag = diagnostics(env)
    env.transport.fail_prepare = True
    instance, key = placed(env)
    diag.poll()
    result = diag.observer.query(account=instance)
    assert result['items'][0]['status'] == 'abandoned'
    c = result['groups'][0]['counts']
    assert c['checkRejectedOpportunities'] == 1
    assert c['noFillOpportunities'] == c['submittedOpportunities'] == 0
    assert env.transport.posts == 0 and env.store.read()['orders'][key]['status'] == 'REJECTED'


def test_platform_rejection_is_distinct_from_local_abandonment_and_fok_zero(env):
    diag = diagnostics(env)
    env.transport.reject_submit = True
    instance, _ = placed(env)
    diag.poll()
    result = diag.observer.query(account=instance)
    assert result['items'][0]['status'] == 'venue_rejected'
    c = result['groups'][0]['counts']
    assert c['checkRejectedOpportunities'] == c['submittedOpportunities'] == 1
    assert c['noFillOpportunities'] == 0 and env.transport.posts == 1


def test_explicit_fok_zero_is_recorded_without_inventing_a_loss(env):
    diag = diagnostics(env)
    def zero(_):
        env.transport.posts += 1
        return dict(rejected=True, code='fok_not_filled')
    env.transport.submit = zero
    instance, _ = placed(env)
    diag.poll()
    result = diag.observer.query(account=instance)
    c = result['groups'][0]['counts']
    assert result['items'][0]['status'] == 'no_fill'
    assert c['noFillOpportunities'] == 1 and c['unitPnlSamples'] == c['filledOpportunities'] == 0
    account = env.store.read()['instances'][instance]['account']
    assert account['step'] == account['losses'] == 0


def test_retry_is_another_attempt_but_same_opportunity(env):
    diag = diagnostics(env)
    instance, key = placed(env)
    original = deepcopy(env.store.read()['orders'][key])
    second = deepcopy(original)
    second.update(id='retry-order', attempt=2, rootOrderId=key)
    with env.store.transaction() as state:
        state['orders'][second['id']] = second
        env.store.event('ORDER_INTENT', at_us=NOW+1_000_000, order=second, decisionId=second['decisionId'])
    diag.poll()
    result = diag.observer.query(account=instance)
    assert result['total'] == 2 and result['groups'][0]['counts']['opportunities'] == 1


def test_shadow_uses_actual_encoded_shares_and_truncation_is_unknown(env):
    _, key = placed(env)
    order = env.store.read()['orders'][key]
    evidence = deepcopy(order['comparisonEvidence'])
    result = shadow(order, evidence)
    assert result['shadowStatus'] == 'would_fill_snapshot'
    assert D(result['shadowQuantity']) == D(order['execution']['shares'])
    book = evidence['submissionSnapshot']['books'][order['side']]
    book.update(asks=[['.4', '.01']], coverage='top20_only')
    assert shadow(order, evidence)['shadowStatus'] == 'unknown'
    book['coverage'] = 'complete_asks'
    assert shadow(order, evidence)['shadowStatus'] == 'insufficient_depth'
    evidence['submissionSnapshot']['timeSync']['status'] = 'unsynced'
    assert shadow(order, evidence)['shadowStatus'] == 'unknown'


def test_bid_only_updates_cannot_refresh_trade_asks_or_verification(env):
    feed = Feed(env.core, env.store)
    feed.market = snapshot()['market']
    event = dict(event_type='book', asset_id='10001', timestamp=str(NOW//1000),
                 asks=[dict(price='.4', size='100')], bids=[dict(price='.39', size='100')])
    feed.book_event(event, NOW)
    original = deepcopy(feed.books)
    revision = deepcopy(feed.book_revisions)
    feed.book_event(dict(event_type='price_change', timestamp=str((NOW+1_000_000)//1000),
        price_changes=[dict(asset_id='10001', side='BUY', price='.38', size='200')]), NOW+1_000_000)
    assert feed.books == original and feed.book_revisions == revision
    quote = feed.diagnostic_snapshot(NOW+1_000_000)['books']['UP']
    assert quote['sourceUs'] == NOW and quote['bidSourceUs'] == NOW+1_000_000
    assert ['0.38', '200'] in [list(v) for v in quote['bids']]
    # Older bid-only data is also rejected independently.
    feed.book_event(dict(event, bids=[dict(price='.1', size='1')]), NOW+2_000_000)
    assert feed.diagnostic_bids['UP']['sourceUs'] == NOW+1_000_000


def test_mirrored_diagnostics_match_authority_without_changing_strategy_core():
    root = Path(__file__).resolve().parents[1]
    target = root/'src/arb_research/execution_telemetry'
    manifest = json.loads((root/'telemetry-snapshot.json').read_text())
    assert set(manifest['files']) == {p.name for p in target.glob('*.py')}
    for name, expected in manifest['files'].items():
        assert hashlib.sha256((target/name).read_bytes()).hexdigest() == expected
    origin = root.parent/'arbitrage-research/src/arb_research/execution_telemetry'
    if origin.is_dir():
        for path in origin.glob('*.py'):
            assert path.read_bytes() == (target/path.name).read_bytes()
    descriptor = json.loads((root/'core-snapshot.json').read_text())
    assert 'execution_telemetry' not in json.dumps(descriptor)
