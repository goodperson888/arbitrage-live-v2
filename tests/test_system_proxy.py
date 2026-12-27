"""System preferences are fixtures; no outbound network or real account."""
import asyncio
import json
from concurrent.futures import Future

import pytest

from arbitrage_live_v2 import network, runtime_errors, system_proxy
from arbitrage_live_v2.common import Rejected
from arbitrage_live_v2.marketdata import Feed
from arbitrage_live_v2.network import BLOCKED, NetworkSettings, profile, route_url, startup
from conftest import NOW, activate, drain

A = 'http://127.0.0.1:51897'
B = 'http://127.0.0.1:7897'


def mac(**props):
    return system_proxy.mac_address('<dictionary> {\n' + ''.join(
        f'  {k} : {v}\n' for k, v in props.items()) + '}')


def test_mac_windows_static_and_no_proxy():
    win = system_proxy.windows_address
    assert mac(HTTPEnable=1, HTTPProxy='localhost', HTTPPort=7890, HTTPSEnable=1,
               HTTPSProxy='127.0.0.1', HTTPSPort=51897) == A
    assert mac(HTTPEnable=1, HTTPProxy='::1', HTTPPort=7897) == 'http://[::1]:7897'
    assert mac(HTTPEnable=0) is None and win({'ProxyEnable': 0, 'ProxyServer': A}) is None
    assert win(dict(ProxyEnable=1, ProxyServer='127.0.0.1:7897')) == B
    assert win(dict(ProxyEnable=1, ProxyServer='http=localhost:1;https=127.0.0.1:51897;socks=bad')) == A
    assert win(dict(ProxyEnable=1, ProxyServer='https=https://localhost:7897')) == 'https://localhost:7897'


@pytest.mark.parametrize('detect', [lambda: mac(SOCKSEnable=1), lambda: mac(ProxyAutoConfigEnable=1),
    lambda: mac(ProxyAutoDiscoveryEnable=1), lambda: mac(HTTPEnable=1),
    lambda: system_proxy.windows_address(dict(ProxyEnable=1, ProxyServer='socks=localhost:1')),
    lambda: system_proxy.windows_address(dict(AutoConfigURL='SECRET')),
    lambda: 'http://user:SECRET@localhost:1234', lambda: 'http://localhost:3333/SECRET',
    lambda: system_proxy.mac_address('')])
def test_unusable_system_routes_fail_closed_without_leaks(env, monkeypatch, detect):
    monkeypatch.setattr(system_proxy, 'system_address', detect)
    settings = env.engine.network_settings = NetworkSettings(env.store, *startup(env.store), True,
        checker=lambda _: pytest.fail('must not fall back'))
    assert settings.problem and settings.restart_required and route_url(settings.active) == BLOCKED
    settings.test(profile('auto'))
    settings.future.result(3)
    assert settings.diagnostic['error'] and 'SECRET' not in json.dumps(settings.snapshot())
    assert any(settings.problem in reason for reason in env.engine.state()['gates'])
    assert not env.transport.posts


def test_auto_change_loss_restart_and_recovery_wait_for_readers(env, monkeypatch):
    route = [A]
    monkeypatch.setattr(system_proxy, 'system_address', lambda: route[0])
    eng, calls = env.engine, []
    owner = activate(env, sizing='martin11')
    settings = eng.network_settings = NetworkSettings(env.store, *startup(env.store), True)
    assert settings.snapshot()['saved'] == profile('auto') and settings.active['proxyUrl'] == A
    with env.store.transaction() as s:
        s['instances'][owner]['account'].update(step=3, cyclePnl='-7')
        s['orders']['o'] = dict(id='o', instanceId=owner, status='UNKNOWN', reserve='8', createdUs=NOW)
    env.feed.running = True
    env.feed.request_reconnect = lambda profile: calls.append(('feed', route_url(profile)))
    monkeypatch.setattr(type(env.transport), 'switch_proxy', lambda self, url: calls.append(('sdk', url)), raising=False)
    env.transport.wallet = lambda: dict(atUs=NOW, balance='100', allowance='100')
    eng.live_enabled = True
    eng.refresh_system_proxy()
    assert eng.live_enabled and not calls
    reader = eng.jobs['wallet:wallet'] = Future()
    route[0] = B
    eng.refresh_system_proxy()
    assert settings.pending and not eng.live_enabled and not calls
    reader.set_result(None)
    assert eng.apply_pending_network()
    drain(eng)
    assert calls == [('sdk', B), ('feed', B)]
    route[0] = None
    eng.live_enabled = True
    eng.refresh_system_proxy()
    assert not eng.live_enabled and settings.problem == network.MISSING
    assert calls[-2:] == [('sdk', BLOCKED), ('feed', BLOCKED)]
    with pytest.raises(Rejected, match='原系统代理'):
        eng.save_network(profile('auto'))
    resumed = NetworkSettings(env.store, *startup(env.store), True)
    assert resumed.problem and route_url(resumed.active) == BLOCKED
    resumed.close()
    route[0] = A
    eng.refresh_system_proxy()
    drain(eng)
    assert not eng.live_enabled and not settings.problem and not settings.restart_required
    assert calls[-2:] == [('sdk', A), ('feed', A)] and not env.transport.posts
    data = env.store.read()
    assert data['instances'][owner]['account']['step'] == 3 and data['orders']['o']['status'] == 'UNKNOWN'
    assert data['wallet']['atUs'] == NOW
    env.store.verify_events()


@pytest.mark.parametrize('saved', [profile('direct'), profile(proxy_url=A)])
def test_saved_manual_route_ignores_system_changes(env, monkeypatch, saved):
    with env.store.transaction() as s:
        s['networkConfig'] = saved
    monkeypatch.setattr(system_proxy, 'system_address', lambda: pytest.fail('no OS checks in manual mode'))
    settings = env.engine.network_settings = NetworkSettings(env.store, *startup(env.store), True)
    env.engine.refresh_system_proxy()
    assert settings.active == saved


def test_no_proxy_default_and_tls_diagnostic_redaction(env, monkeypatch):
    monkeypatch.setattr(system_proxy, 'system_address', lambda: None)

    async def fail(value):
        assert value == profile('direct')
        raise FileNotFoundError('/private/SECRET.pem')

    settings = env.engine.network_settings = NetworkSettings(env.store, *startup(env.store), checker=fail)
    assert settings.active == profile('direct') and settings.automatic
    settings.test(profile('auto'))
    settings.future.result(3)
    assert '本地安全连接' in settings.diagnostic['error']
    logs = runtime_errors.latest(env.store)
    assert logs[0]['errorType'] == 'FileNotFoundError'
    assert 'SECRET' not in json.dumps([logs, settings.snapshot()])


def test_blocked_feed_opens_no_client_and_stops_cleanly(env, monkeypatch):
    monkeypatch.setattr('httpx.AsyncClient', lambda **kw: pytest.fail('unexpected client'))
    feed = Feed(env.core, env.store, proxy=BLOCKED)

    async def check():
        task = asyncio.create_task(feed.run())
        await asyncio.sleep(0)
        assert feed.running
        feed.stop_event.set()
        await asyncio.wait_for(task, 2)
        assert not feed.running

    asyncio.run(check())
