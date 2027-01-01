"""Offline cross-family host tests. No credentials, account SDK or network feeds."""
import asyncio
import json
from copy import deepcopy
from decimal import Decimal as D
from pathlib import Path
import subprocess
import sys
import threading
from urllib.request import Request, urlopen

import pytest

from arbitrage_live_v2.common import Rejected, canonical, digest
from arbitrage_live_v2.engine import Engine
from arbitrage_live_v2.marketdata import Feed, Features, MINUTE
from arbitrage_live_v2.server import make_server
from conftest import NOW, START, drain, fill, snapshot

UID = 'T121_S147_H4'


def history(core, count=105, burst=2, received=START, close=101.):
    f = Features(core)
    for i in reversed(range(1, count+1)):
        t = START-i*MINUTE
        f.minute(dict(openUs=t, endUs=t+MINUTE, open=100., high=max(102., close), low=99., close=close,
                      volume=burst if i <= 5 else 1.), received)
    return f


def activate_t121(e, *, mock=False, uid=UID, burst=2):
    b = e.core.t121_bundle.build_bundle(uid)
    e.engine.import_bundle(canonical(b))
    key = e.engine.activate(b['contentHash'])
    e.feed.value['data'] = {'t121': history(e.core, burst=burst).snapshot()['t121']}
    e.feed.value['feed'].update(spot=None, opens={})
    # Match the real feed: snapshots share an immutable published candle buffer.
    e.feed.snapshot = lambda now=None: dict(deepcopy({k:v for k,v in e.feed.value.items() if k != 'data'}),
                                            data=e.feed.value['data'].copy())
    if mock:
        e.engine.configure(dict(fokRetryEnabled=True, amountMode='principal'))
        e.engine.sync_wallet()
        e.engine.enable('开启真实交易')  # Test fixture only, MockTransport.
    return key


def test_catalogue_and_unchanged_inventory_descriptor(core):
    assert core.descriptor['sourceHash'] == '444776785f9df3f8894f095ee7e4a91d3ef15c9fadbe7d28c30db13c89b97a55'
    ids = {f'T121_S{s}_H{h}' for _, variants in core.t121_bundle.ROWS for s, _, h in variants}
    assert len(ids) == 937
    for uid in ids:
        package = core.t121_bundle.build_bundle(uid)
        assert core.validate(canonical(package))['strategy']['id'] == uid
    with pytest.raises(Rejected, match='重新'):
        core.validate(canonical(dict(packageType='arbitrage.paper.t121',paperOnly=True)))
    package['strategy']['definition']['minRemaining'] = 1
    package['definitionHash'] = digest({k:package[k] for k in ('runtime','strategy','sizing')})
    package.pop('contentHash')
    package['contentHash'] = digest(package)
    with pytest.raises(Rejected, match='冻结'):
        core.validate(canonical(package))


def test_paper_export_to_local_v2_import_and_activation(env):
    research = Path(__file__).resolve().parents[2]/'arbitrage-research'
    if not (research/'src/arb_research/live/strategy_export.py').is_file():
        pytest.skip('paper project is absent from standalone repository')
    code = '''
import sys,json
from types import SimpleNamespace
sys.path.insert(0,sys.argv[1])
from arb_research.live.candidates.candle_signals import catalogue
from arb_research.live.strategy_export import export_strategy
g,s,f=catalogue()
m=SimpleNamespace(candle=SimpleNamespace(groups=g,specs=s,fingerprint=f,failure=None,closed=False))
print(json.dumps([export_strategy({},source,uid,'martin11',candle_manager=m)[0]
                  for source,uid in [('inventory','T073_A5_NONE'),('t121-v1','T121_S147_H4')]]))
'''
    python = research/'.venv/bin/python'
    packages = json.loads(subprocess.check_output([str(python) if python.exists() else sys.executable,
                            '-IB','-c',code,str(research/'src')],timeout=20))
    server = make_server(env.engine, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    def request(path, data=None):
        req = Request(base+path, data=canonical(data) if data else None,
                      headers={'Content-Type':'application/json','X-CSRF-Token':token} if data else {})
        with urlopen(req, timeout=4) as response:
            return json.load(response)
    try:
        token = request('/api/state')['csrf']
        for b in packages:
            request('/api/import', b)
            request('/api/activate', dict(contentHash=b['contentHash']))
        state = request('/api/state')
        assert {b['runtime']['family'] for b in state['bundles']} == {'inventory','t121'}
        assert not state['liveEnabled'] and not env.transport.posts
        assert state['entryStatus']['available'] and '0/105' in str(state['readiness'])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_observer_signal_no_probe_no_spot_and_missing_or_late_volume(env):
    key = activate_t121(env)
    for n, data in enumerate([history(env.core, 104), history(env.core, received=NOW+2_000_000), history(env.core)]):
        env.feed.value['data'] = data.snapshot()
        env.engine.tick(now=NOW+n*1_000_000)
        account = env.store.read()['instances'][key]['observer']
        assert bool(account['window']) == (n == 2)
    assert account['window'] == dict(side='UP', targetStartUs=START, expiresUs=START+20*MINUTE)
    assert account['lastAttempt'] == account['seenTrigger'] == 'fixture-market'
    assert not env.store.read()['probes'] and not env.transport.posts
    view = env.engine.state()['entryStatus']
    assert view['available'] and view['side'] == 'UP'
    assert '首个1U' not in str(view) and '上根五分钟成交量' in str(view)
    assert len([e for e in env.store.events() if e['type']=='OBSERVED_INTENT']) == 1


def test_old_checkpoint_backfills_volume_once_and_preserves_receipt(env):
    feed = Feed(env.core, env.store)
    old = history(env.core).checkpoint()
    old.pop('volumeMinutes')
    feed.features = Features(env.core, json.loads(canonical(old)))
    feed.now_us = lambda: START+1_500_000
    limits = []
    async def get(url, params):
        width = {'1m':1, '5m':5, '15m':15, '1h':60}[params['interval']]*MINUTE
        if width == MINUTE:
            limits.append(params['limit'])
        return [[(START-i*width)//1000,100,102,99,101,2 if i<=5 else 1,
                 (START-(i-1)*width)//1000-1,9999] for i in reversed(range(params['limit']))]
    feed.get = get
    asyncio.run(feed._bootstrap())
    published = feed.snapshot()['data']['t121']
    bars, ready, n = published.history(START)
    assert n == 105 and ready == START+1_500_000 and bars[0]['volume'] == 10
    feed.now_us = lambda: START+3_000_000
    asyncio.run(feed._bootstrap())
    assert limits == [131,20]
    saved = Feed(env.core, env.store).features.snapshot()['t121']
    assert saved.history(START) == published.history(START)


def test_miss_consumed_and_cannot_be_replaced_by_later_data(env):
    key = activate_t121(env, burst=1)
    env.engine.tick()
    env.feed.value['data'] = history(env.core).snapshot()
    env.engine.tick(now=NOW+1_000_000)
    a = env.store.read()['instances'][key]['observer']
    assert a['seenTrigger'] == 'fixture-market' and not a['lastAttempt'] and not a['window']


def test_current_level_depth_waits_then_strict_cap_one_fok_and_no_retry(env):
    key = activate_t121(env, mock=True)
    with env.store.transaction() as s:
        s['instances'][key]['account'].update(step=2, cycleTrades=2)
    def reject(order):
        env.transport.posts += 1
        return dict(rejected=True, code='fok_not_filled')
    env.transport.submit = reject
    book = env.feed.value['books']['UP']
    book['asks'] = [['.40','3'],['.50','10000']]
    env.engine.tick()
    a = env.store.read()['instances'][key]['account']
    assert a['window'] and not a['lastAttempt'] and not env.transport.posts
    book['asks'].insert(1, ['.49','20'])
    env.engine.clock = lambda: NOW+1_000_000
    env.engine.tick()
    drain(env.engine)
    s = env.store.read()
    inst = s['instances'][key]
    assert len(s['orders']) == 1, inst['reason']
    order = next(iter(s['orders'].values()))
    assert D(order['cap']) == D('.49') and D(order['nominalAmount']) == 4
    assert order['status'] == 'REJECTED' and env.transport.posts == 1, order.get('reason')
    assert inst['config']['fokRetryEnabled'] and not order['executionPolicy']['fokRetryEnabled']
    assert not inst.get('executionRetry') and inst['account']['step'] == 2
    env.engine.tick(now=NOW+2_000_000)
    assert env.transport.posts == 1 and not env.store.read()['probes']


def test_exact_last_minute_blocks_between_signature_and_send(env):
    key = activate_t121(env, mock=True)
    cutoff = START+4*MINUTE
    env.engine.clock = lambda: cutoff-1
    env.transport.clock = env.engine.clock
    value = snapshot(now=cutoff-1)
    value['data'] = env.feed.value['data']
    env.feed.value = value
    env.engine.sync_wallet()
    prepare = env.transport.prepare
    def cross(order):
        env.engine.clock = lambda: cutoff
        return prepare(order)
    env.transport.prepare = cross
    env.engine.tick()
    drain(env.engine)
    state = env.store.read()
    assert env.transport.prepares == 1 and not env.transport.posts
    assert '入场时间' in next(iter(state['orders'].values()))['reason']
    assert state['instances'][key]['account']['step'] == 0


@pytest.mark.parametrize('won,step,gap,after,stop', [(False,0,False,1,False), (True,1,False,0,False),
                                                     (False,10,False,0,True), (False,1,True,0,False)])
def test_only_confirmed_settlement_changes_level(env, won, step, gap, after, stop):
    key = activate_t121(env, mock=True)
    env.engine.tick()
    drain(env.engine)
    order = next(iter(env.store.read()['orders']))
    env.engine.apply_report(order,dict(terminal=True,fills=[fill()],originalQuantity='2'))
    labels = {'fixture-market':dict(winner='UP' if won else 'DOWN', receivedUs=START+301_000_000,
              source='CLOB tokens.winner',conditionId=env.feed.value['market']['conditionId'])}
    with env.store.transaction() as s:
        a = s['instances'][key]['account']
        a['step'] = step
        if gap:
            env.engine._gap(s, NOW+11_000_000, cause='tick_delay')
            assert a['gapPending'] and a['position'] and a['step']==step
        env.engine._settle(s,labels,START+360_000_000)
        env.engine._settle(s,labels,START+361_000_000)
        assert a['step']==after and a['failureStopped']==stop and a['wins']+a['losses']==1
        assert bool(a['window']) == bool(after)
    if stop:
        assert not env.engine.live_enabled


def test_window_expires_without_reset_and_restart_keeps_same_market_attempt(env):
    key = activate_t121(env)
    env.engine.tick()
    other = Engine(env.store,env.core,env.feed,clock=lambda: NOW+1_000_000)
    try:
        other.tick()
        assert not other.live_enabled
        assert len([e for e in env.store.events() if e['type']=='OBSERVED_INTENT']) == 1
        end = START+20*MINUTE
        with env.store.transaction() as s:
            s['instances'][key]['observer']['step'] = 3
            s['market']['endUs'] = end
            s['lastTickUs'] = end-1
        snap = snapshot(now=end+1_000_000)
        snap['market'].update(marketId='next', startUs=end, endUs=end+5*MINUTE)
        other.tick(snap,end+1_000_000)
        a = env.store.read()['instances'][key]['observer']
        assert not a['window'] and a['step']==3
    finally:
        other.close()


def test_reverse_signal_during_fee_outage_locks_window_without_spending_attempt(env):
    key = activate_t121(env,uid='T121_S146_H2')
    fee = env.feed.value.pop('fee')
    env.engine.tick()
    a = env.store.read()['instances'][key]['observer']
    assert a['window']['side']=='DOWN' and not a['lastAttempt']
    env.feed.value.update(data={},fee=fee)
    env.engine.tick(now=NOW+1_000_000)
    a = env.store.read()['instances'][key]['observer']
    assert a['lastAttempt']=='fixture-market' and a['window']['side']=='DOWN'


def test_timeout_and_gap_keep_original_order_until_reconciled(env):
    key = activate_t121(env,mock=True)
    env.transport.fail_submit = True
    env.engine.tick()
    drain(env.engine)
    assert not env.engine.live_enabled
    with env.store.transaction() as s:
        a = s['instances'][key]['account']
        oid = a['pending']['orderId']
        assert s['orders'][oid]['status']=='UNKNOWN'
        env.engine._gap(s,NOW+11_000_000,cause='tick_delay')
        assert a['gapPending'] and not a['window'] and a['pending']['orderId']==oid
    other = Engine(env.store,env.core,env.feed,clock=lambda: NOW+12_000_000)
    try:
        assert env.store.read()['instances'][key]['account']['pending']['orderId']==oid
        assert not other.live_enabled and env.transport.posts==1
        other.apply_report(oid,dict(terminal=True,fills=[],originalQuantity='2'))
        a = env.store.read()['instances'][key]['account']
        assert not a['pending'] and not a['gapPending'] and not a['losses'] and a['step']==0
    finally:
        other.close()


def test_configuration_stays_with_instance_and_inactive_retry_defaults_survive(env):
    from conftest import bundle

    e = env.engine
    candle = activate_t121(env)
    other = bundle(env.core, sizing='fixed')
    e.import_bundle(canonical(other))
    inventory = e.activate(other['contentHash'])
    e.configure(dict(expectedInstanceId=inventory, fokRetryEnabled=True, fokMaxRetries=4))
    e.activate(env.store.read()['instances'][candle]['contentHash'])
    before = env.store.read()['instances'][candle]['config']
    for apply in (e.preview_config, e.configure):
        with pytest.raises(Rejected, match='策略实例已切换'):
            apply(dict(expectedInstanceId=inventory, maxOrder='50'))
    assert env.store.read()['instances'][candle]['config'] == before
    draft = dict(expectedInstanceId=candle, maxOrder='9')
    policy = e.preview_config(draft)['executionPolicy']
    assert policy['firstSubmissionOnly'] and not policy['fokRetryEnabled']
    e.configure(draft)
    assert env.store.read()['instances'][candle]['config']['maxOrder'] == '9'
    for new in (False, True):
        e.activate(other['contentHash'], new_instance=new)
        policy = e.state()['executionPolicy']
        assert policy['fokRetryEnabled'] and policy['fokMaxRetries'] == 4
    assert not e.live_enabled and not env.transport.posts


def test_common_execution_preset_preserves_old_instances_and_legacy_absence(env):
    from conftest import bundle
    e = env.engine
    with env.store.transaction() as s:
        s['config'].pop('localBookRecheck', None)  # ledger created before opt-in was available
    old = activate_t121(env)
    assert e.state()['executionDefaults']['localBookRecheck'] is False
    item = bundle(env.core, sizing='fixed')
    e.import_bundle(canonical(item))
    e.activate(item['contentHash'])
    e.configure(dict(localBookRecheck=True, depthReview='final', fokRetryEnabled=True))
    e.activate(env.store.read()['instances'][old]['contentHash'])
    assert not e.state()['executionPolicy'].get('localBookRecheck')
    e.configure(dict(baseAmount='3'))
    defaults = e.state()['executionDefaults']
    assert defaults['localBookRecheck'] and defaults['depthReview']=='final' and defaults['fokRetryEnabled']
    draft = {k:v for k,v in defaults.items() if not k.startswith('fok')}
    assert e.preview_config(draft)['executionPolicy']['localBookRecheck']
    assert not e.state()['executionPolicy'].get('localBookRecheck')
    e.configure(draft)
    assert e.state()['config']['baseAmount']=='3' and not e.state()['executionPolicy']['fokRetryEnabled']
    e.activate(item['contentHash'], new_instance=True)
    assert e.state()['executionPolicy']['localBookRecheck'] and e.state()['executionPolicy']['fokRetryEnabled']
