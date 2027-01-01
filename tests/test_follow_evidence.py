"""Only synthetic samples and local mock orders."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from arbitrage_live_v2 import client_comparison, follow_evidence as follow
from arbitrage_live_v2.comparison_projection import Projection
from conftest import NOW, START, drain
from test_t121 import activate_t121, history

SECOND = 1_000_000
NEXT = START + follow.ROUND


def trace(start=NEXT, offset=0, iid='a', mode='live'):
    return dict(instanceId=iid, marketStartUs=start, atUs=start+offset*SECOND, mode=mode, side='UP')


def test_samples_skip_holes_and_do_not_mix_sessions():
    counter = follow.Samples()
    account = dict(window=dict(side='UP', targetStartUs=START, expiresUs=NEXT+follow.ROUND))
    for i, code in [(0,'position'), (1,'position'), (8,'settlement_wait'), (9,'wallet_wait'), (10,'intent')]:
        row = trace(offset=i)
        counter.record(row, account, code, 1)
    info = row['follow']
    assert (info['roundIndex'], info['horizon']) == (2, 2)
    assert info['waits'] == dict(positionUs=SECOND, settlementUs=SECOND, walletUs=SECOND,
                                 sampledUs=3*SECOND, segments=2)
    for i, iid, mode, generation in [(11,'a','observe',1), (12,'b','observe',1), (13,'b','observe',2), (5,'b','observe',2)]:
        row = trace(offset=i, iid=iid, mode=mode)
        counter.record(row, account, 'position', generation)
        assert row['follow']['waits']['sampledUs'] == 0
    w = account['window']
    assert not follow.window(w, NEXT+follow.ROUND) and not follow.window(w, NEXT+1)
    assert not follow.window(w, START, 'DOWN')
    assert follow.window(dict(w, expiresUs=2**63-1), NEXT) == dict(windowStartUs=START, roundIndex=2, horizon=0)


def test_t121_mock_export_includes_same_tick_evidence(env):
    activate_t121(env, mock=True, uid='T121_S153_H2')
    env.feed.value['data'] = history(env.core, close=104.).snapshot()
    with env.store.transaction() as s:
        s['wallet']['atUs'] = 0
        s['settlementRefreshEpoch'] = 1
    env.engine.tick()
    assert env.transport.posts == 0
    env.engine.clock = env.transport.clock = lambda: NOW + SECOND
    env.engine.sync_wallet()
    env.engine.tick()
    drain(env.engine)
    assert env.transport.posts == 1
    packet = client_comparison.report(env.store, dict(startUs=START, endUs=NEXT))
    order = next(iter(packet['orders'].values()))
    attempt = next(e['details']['account']['pending'] for e in packet['events'] if e['type']=='ATTEMPT')
    sample = next(o['decisionTrace'] for o in packet['observations'] if o['atUs']==NOW+SECOND)
    info = order['comparisonContext']['follow']
    assert info == sample['follow'] == attempt['comparisonContext']['follow']
    assert info['windowStartUs'] == START and info['roundIndex'] == 1 and info['horizon'] == 2
    assert info['waits']['settlementUs'] == SECOND and info['waits']['positionUs'] == 0
    assert 'previousOutcome' not in info
    assert order['comparisonContext']['evidence']['present']['executionTiming']
    # The adjacent paper project is optional in standalone V2 checkouts.
    project = Path(__file__).resolve().parents[2] / 'arbitrage-research'
    if (project/'src/arb_research/live/reconciliation/client_contract.py').exists():
        exe = project/'.venv/bin/python'
        code = '''import sys,json
sys.path.insert(0,sys.argv[1])
from arb_research.live.reconciliation.client_contract import normalize
r=normalize(json.load(sys.stdin))
assert len(r['orders'])==1 and r['traces'] and r['comparisonPolicy']['version']==2
from importlib.util import find_spec
if find_spec('arb_research.live.reconciliation.follow'):
    order=next(iter(r['orders'].values()))['order']
    attempt=next(e['details']['account']['pending'] for e in r['events'] if e['type']=='ATTEMPT')
    info=order['comparisonContext']['follow']
    assert info==attempt['comparisonContext']['follow'] and info['waits']['settlementUs']==1_000_000
    assert any(t['trace'].get('follow')==info for t in r['traces'])
'''
        subprocess.run([str(exe) if exe.exists() else sys.executable,'-IB','-c',code,str(project/'src')],
                       input=json.dumps(packet), text=True, timeout=20, check=True)


def prior_order(status, **extra):
    return dict(instanceId='a', market=dict(startUs=START), comparisonContext={}, status=status, **extra)


def packet(orders, *rows, start=START):
    return dict(startUs=start, events=[], positions={}, orders=orders,
                observations=[dict(decisionTrace=r) for r in rows])


@pytest.mark.parametrize('status,extra,outcome', [
    ('REJECTED', dict(rejectionCode='fok_not_filled'), 'fok_zero'),
    ('REJECTED', dict(rejectionCode='invalid_nonce'), 'rejected'),
    ('UNKNOWN', dict(rejectionCode='fok_not_filled'), 'unknown'),
    ('ACKNOWLEDGED', {}, 'pending'), ('PARTIAL_FILLED', {}, 'partial'),
])
def test_previous_market_outcome_is_not_shared_between_instances_or_observe(status, extra, outcome):
    live, obs, other = trace(), trace(mode='observe'), trace(iid='b')
    data = packet({'x': prior_order(status, **extra)}, live, obs, other)
    follow.annotate(data, {'x': NOW})
    assert live['follow']['previousOutcome'] == outcome
    assert 'follow' not in obs and 'follow' not in other
    limited = trace()
    follow.annotate(packet(data['orders'], limited, start=START+1), {'x':NOW})
    assert 'follow' not in limited


def test_retry_and_resolution_are_not_backdated():
    first, second, last = trace(offset=1), trace(offset=6), trace(offset=75)
    rows = {'x': prior_order('FILLED'), 'y': prior_order('REJECTED', rejectionCode='fok_not_filled')}
    data = packet(rows, first, second, last)
    data['positions']['p'] = dict(orderId='x', resolvedUs=NEXT+72*SECOND, availableUs=NEXT+60*SECOND)
    follow.annotate(data, {'x':NEXT+3*SECOND, 'y':NOW})
    assert first['follow']['previousOutcome'] == 'pending'
    assert second['follow']['previousOutcome'] == 'filled' and 'previousResolvedUs' not in second['follow']
    assert last['follow']['previousResolvedUs'] == NEXT+72*SECOND
    assert last['follow']['previousAvailableUs'] == NEXT+60*SECOND


def test_local_block_and_no_order_are_distinct_from_missing_evidence():
    current, other, missing = trace(), trace(iid='b'), trace(iid='c')
    data = packet({}, current, other, missing, trace(START,iid='b'), trace(START,iid='c',mode='observe'))
    data['events'].append(dict(type='RISK_REJECTED', atUs=NOW, details=dict(instanceId='a')))
    follow.annotate(data, {})
    assert current['follow']['previousOutcome'] == 'local_blocked'
    assert other['follow']['previousOutcome'] == 'no_order_observed'
    assert 'follow' not in missing


def test_projection_excludes_untrusted_context_and_reports_single_reason():
    proj = Projection(b'synthetic')
    secret = 'private-test-marker'
    ev = dict(configHash=secret, sourceHash=secret, contentHash=secret, definitionHash=secret,
              step=11, budget=secret, initialCapital=secret, cap=secret, accountBefore={'availableUs':secret})
    safe = proj.trade(dict(comparisonEvidence=ev))
    assert secret not in json.dumps(safe) and 'step' not in safe['comparisonContext']['runtime']
    reason = 'UP缺少有效的新推送或完整盘口核验'
    result = proj.event('SIGN_GATE_REJECTED', NOW, dict(reason=reason+secret))
    assert result['reasons'] == [reason] and result['reasonEvidence']['inputCount'] == 1
    assert secret not in json.dumps(result)
    assert not follow.public(dict(version=1, previousOutcome=secret, waits={'segments':secret}), START, NOW)
