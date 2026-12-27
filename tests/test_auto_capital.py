"""Offline funding scenarios against a temporary ledger and MockTransport."""
from decimal import Decimal as D

import pytest

from arbitrage_live_v2 import risk
from arbitrage_live_v2.common import Rejected, canonical
from arbitrage_live_v2.engine import Engine
from conftest import NOW, bundle, drain


def start(env, sizing='t121'):
    package = (env.core.t121_bundle.build_bundle('T121_S351_H2') if sizing == 't121'
               else bundle(env.core, sizing=sizing))
    env.engine.import_bundle(canonical(package))
    return env.engine.activate(package['contentHash'])


def wallet(env, balance, allowance='10000'):
    env.transport.wallet = lambda: dict(balance=str(balance), allowance=str(allowance), atUs=NOW, status='模拟核对')
    env.engine.sync_wallet()
    return env.engine.state()['capital']


def test_fresh_auto_wallet_and_coverage(env):
    key = start(env)
    before = env.engine.state()['capital']
    assert before['capitalMode'] == 'auto' and before['coverageThroughLevel'] is None
    assert not before['projection']['allowed']
    assert [i['field'] for i in before['projection']['issues']] == ['wallet']
    c = wallet(env, 200)
    assert c['platformThroughLevel'] == c['coverageThroughLevel'] == 7
    assert D(c['coverageWorst']) == 127
    stop = c['coverageStop']
    assert stop['level'] == 8 and D(stop['required']) == 255 and D(stop['shortfall']) == 55
    assert D(stop['budget']) == 128 and c['plan']['maxLevels'] == 11
    original = env.store.read()['instances'][key]['configHash']
    assert wallet(env, 255)['coverageThroughLevel'] == 8
    assert wallet(env, 255, '126.99')['coverageThroughLevel'] == 6
    assert wallet(env, '0.99')['coverageThroughLevel'] == 0
    assert wallet(env, 2047)['coverageThroughLevel'] == 11
    assert env.store.read()['instances'][key]['configHash'] == original
    assert not env.engine.live_enabled and not env.transport.posts


def test_losses_then_deposit_never_resize_or_reset(env):
    key = start(env, 'martin11')
    wallet(env, 200)
    with env.store.transaction() as s:
        i = s['instances'][key]
        cycle = i['account']['cycleId']
        i['account'].update(cash='73', step=7, pnl='-127', cycleTrades=7, cycleInvested='127', cyclePnl='-127')
        s['pnl'] = '-127'
        s['daily'][risk.project(s, i, NOW, '0')['dayUtc']] = '-127'
    c = wallet(env, 73)
    assert c['plan']['currentLevel'] == 8 and D(c['plan']['nextBudget']) == 128
    assert not c['projection']['allowed'] and D(c['projection']['instanceAvailable']) == 73
    assert D(c['coverageStop']['shortfall']) == 55
    with pytest.raises(Rejected, match='不足|超过'):
        env.engine.enable('开启真实交易')  # MockTransport only
    assert env.transport.prepares == env.transport.posts == 0
    c = wallet(env, 128)
    assert c['projection']['allowed'] and c['coverageThroughLevel'] == 8
    assert D(c['projection']['projectedDailyLoss']) == 255
    assert c['cycle']['id'] == cycle and c['cycle']['pnl'] == '-127'
    assert not env.engine.live_enabled
    assert wallet(env, 128)['projection']['instanceAvailable'] == c['projection']['instanceAvailable']
    env.engine.activate(env.store.read()['instances'][key]['contentHash'], new_instance=True)
    assert D(env.engine.state()['capital']['projection']['globalRemaining']) == 128


def test_manual_drafts_and_saved_limits_survive_restart(env):
    key = start(env)
    env.engine.configure(dict(capitalMode='custom'))
    assert wallet(env, 200)['coverageThroughLevel'] == 3
    before = env.store.read()
    assert env.engine.preview_config(dict(capitalMode='auto'))['coverageThroughLevel'] == 7
    assert env.store.read() == before
    with pytest.raises(Rejected, match='自动分档'):
        env.engine.configure(dict(capitalMode='full'))
    with pytest.raises(Rejected, match='手填'):
        env.engine.configure(dict(capitalMode='auto', maxOrder='1'))
    env.engine.close()
    e = Engine(env.store, env.core, env.feed, transport=env.transport, clock=lambda: NOW)
    try:
        assert e.state()['config']['capitalMode'] == 'custom'
        e.sync_wallet()
        assert e.state()['capital']['coverageThroughLevel'] == 3
        e.configure(dict(capitalMode='auto'))
        assert e.state()['capital']['coverageThroughLevel'] == 7
        assert not e.live_enabled and e.state()['active'] == key
        e.configure(dict(maxDailyLoss='10'))
        assert e.state()['config']['capitalMode'] == 'custom'
        assert e.state()['capital']['coverageThroughLevel'] == 3
    finally:
        e.close()


def test_fixed_fees_stale_and_external_orders(env):
    start(env, 'fixed')
    assert wallet(env, 1)['coverageThroughLevel'] == 1
    env.engine.configure(dict(amountMode='principal'))
    c = env.engine.state()['capital']
    assert D(c['plan']['nextBudget']) > 1 and c['coverageThroughLevel'] == 0
    assert wallet(env, c['plan']['nextBudget'])['coverageThroughLevel'] == 1
    env.feed.value['fee'] = None
    assert env.engine.state()['capital']['coverageThroughLevel'] is None
    env.transport.open_orders = lambda: [dict(remoteId='external')]
    assert wallet(env, 999)['projection']['allowed'] is False
    assert D(env.store.read()['autoCapitalPeak']) == D(c['plan']['nextBudget'])
    env.transport.open_orders = lambda: []
    wallet(env, 200)
    env.engine.clock = lambda: NOW + 60_000_000
    assert not env.engine.state()['capital']['projection']['allowed']


def test_auto_observation_without_wallet_has_no_trading_cash(env):
    key = start(env, 'martin11')
    env.engine.tick(env.feed.value, NOW)
    s = env.store.read()
    assert any(e['type'] == 'OBSERVED_INTENT' for e in env.store.events())
    assert D(s['instances'][key]['account']['cash']) == 0 and not s['orders']
    assert not env.engine.state()['capital']['projection']['allowed']


def test_credited_profit_is_not_a_second_deposit(env):
    key = start(env)
    wallet(env, 200)
    with env.store.transaction() as s:
        s['pnl'] = s['peakEquity'] = '5'
        s['instances'][key]['account'].update(pnl='5', cash='205')
        s['payoutReceivable'] = '10'
    assert wallet(env, 0)['coverageThroughLevel'] == 0
    assert D(wallet(env, 205)['projection']['instanceBookCash']) == 205
    assert D(wallet(env, 225)['projection']['instanceBookCash']) == 225
    env.engine.configure(dict(capitalMode='custom'))
    assert D(env.engine.state()['capital']['projection']['instanceBookCash']) == 105


def test_auto_send_rechecks_allowance_after_mock_signing(env):
    key = start(env, 'martin11')
    env.engine.configure(dict(baseAmount='2'))
    wallet(env, 2)
    env.engine.enable('开启真实交易')  # Test transport, no credentials or network.
    original = env.transport.prepare

    def prepare(order):
        result = original(order)
        with env.store.transaction() as s:
            s['wallet']['allowance'] = '1.99'
        return result

    env.transport.prepare = prepare
    env.engine.tick(env.feed.value, NOW)
    drain(env.engine)
    s = env.store.read()
    assert env.transport.prepares == 1 and env.transport.posts == 0
    assert next(iter(s['orders'].values()))['status'] == 'REJECTED'
    assert s['instances'][key]['account']['step'] == 0
    assert any(e['type'] == 'SEND_GATE_REJECTED' for e in env.store.events())
