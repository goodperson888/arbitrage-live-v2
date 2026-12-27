import asyncio
from copy import deepcopy
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from arbitrage_live_v2.common import Rejected, canonical, now_us
from arbitrage_live_v2.marketdata import Feed
from arbitrage_live_v2.network import DEFAULT_PROXY, NetworkSettings, check_public_connections, normalize, profile, startup
from arbitrage_live_v2.server import make_server
from arbitrage_live_v2.store import Store
from conftest import activate


@pytest.mark.parametrize("value", [
    dict(mode="proxy", proxyUrl="socks5://127.0.0.1:7890"),
    dict(mode="proxy", proxyUrl="http://user:DO_NOT_ECHO_SECRET@127.0.0.1:7890"),
    dict(mode="proxy", proxyUrl="http://127.0.0.1:0"),
    dict(mode="proxy", proxyUrl="http://127.0.0.1:65536"),
    dict(mode="proxy", proxyUrl="http://127.0.0.1:7890/path"),
    dict(mode="proxy", proxyUrl="http://127.0.0.1:7890?key=DO_NOT_ECHO_SECRET"),
    dict(mode="proxy", proxyUrl="http://127.0.0.1:\n7890"),
    dict(mode="proxy", proxyUrl="http://[bad-ip]:7890"),
    dict(mode="proxy", proxyUrl=None), dict(mode=[]),
    dict(mode="direct", proxyUrl=DEFAULT_PROXY), dict(mode="direct", version=True),
    dict(mode="direct", extra=True),
], ids=["socks", "embedded-secret", "zero-port", "large-port", "path", "query", "control", "invalid-host", "missing", "invalid-mode", "direct-url", "version", "unknown"])
def test_proxy_validation_rejects_bad_addresses_without_echoing_secrets(value):
    with pytest.raises(Rejected) as exc:
        normalize(value)
    assert "DO_NOT_ECHO_SECRET" not in str(exc.value)


def test_proxy_normalization_and_startup_precedence_are_local_and_persistent(tmp_path, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://system-proxy.invalid:1234")
    monkeypatch.setenv("HTTPS_PROXY", "http://system-proxy.invalid:1234")
    store = Store(tmp_path / "network-ledger")
    try:
        active, source = startup(store, environ={})
        assert active == profile('auto') and source == "default"
        monkeypatch.setattr('arbitrage_live_v2.system_proxy.system_address', lambda: DEFAULT_PROXY)
        assert normalize(dict(mode="proxy", proxyUrl=" HTTP://LOCALHOST:8080/ "))["proxyUrl"] == "http://localhost:8080"
        assert profile(proxy_url="http://[::1]:7890")["proxyUrl"] == "http://[::1]:7890"
        settings = NetworkSettings(store, active, source)
        settings.save(profile("direct"))
        assert settings.snapshot()["restartRequired"] and settings.active["proxyUrl"] == DEFAULT_PROXY
        settings.close()
    finally:
        store.close()
    reopened = Store(tmp_path / "network-ledger")
    try:
        saved, source = startup(reopened, environ={})
        assert saved == profile("direct") and source == "saved"
        assert startup(reopened, environ={"ARB_V2_PROXY": "http://127.0.0.1:8899"})[1] == "environment"
        assert startup(reopened, cli_proxy=DEFAULT_PROXY, environ={"ARB_V2_PROXY": "bad"}) == (profile(), "cli")
        assert startup(reopened, direct=True, environ={"ARB_V2_PROXY": "bad"}) == (profile("direct"), "cli")
        resumed = NetworkSettings(reopened, saved, source)
        assert not resumed.snapshot()["restartRequired"]
        resumed.close()
        assert __import__('os').environ["HTTP_PROXY"] == "http://system-proxy.invalid:1234"
    finally:
        reopened.close()


def test_save_pauses_without_changing_transport_or_round_and_blocks_enable_until_restart(env):
    activate(env, sizing="martin11")
    settings = NetworkSettings(env.store, profile(), "default", True)
    env.engine.network_settings = settings
    with env.store.transaction() as s:
        account = s["instances"][s["active"]]["account"]
        account.update(step=3, cyclePnl=-7.0)
        s["orders"]["old-unknown"] = dict(id="old-unknown", instanceId=s["active"], status="UNKNOWN", reserve="2", createdUs=-1)
    before = deepcopy(env.store.read()["instances"])
    env.engine.live_enabled = True  # Simulate an already enabled process; no order is submitted.
    env.engine.pause("代理保存测试")
    settings.save(profile(proxy_url="http://127.0.0.1:8899"))
    assert not env.engine.live_enabled
    assert settings.active["proxyUrl"] == DEFAULT_PROXY
    assert env.store.read()["instances"] == before
    assert env.store.read()["orders"]["old-unknown"]["reserve"] == "2"
    assert any("重新启动" in reason for reason in env.engine.state()["gates"])
    with pytest.raises(Rejected, match="重新启动"):
        env.engine.enable("开启真实交易")
    assert env.transport.posts == 0
    env.store.verify_events()


def test_diagnostics_are_serial_and_do_not_save_pause_or_connect_accounts(env):
    release = threading.Event()

    async def checker(value):
        while not release.is_set():
            await asyncio.sleep(.01)
        return [dict(id="fixture", label="离线Mock", status="ok", latencyMs=1, detail="fixture")]

    settings = NetworkSettings(env.store, profile(), "default", True, checker=checker)
    env.engine.network_settings = settings
    env.engine.live_enabled = True
    try:
        assert settings.test(profile("direct")) == dict(queued=True, saved=False)
        assert settings.snapshot()["diagnostic"]["status"] == "running"
        with pytest.raises(Rejected, match="正在测试"):
            settings.test(profile())
    finally:
        release.set()
    settings.future.result(timeout=3)
    assert settings.snapshot()["diagnostic"]["status"] == "passed"
    assert "networkConfig" not in env.store.read()
    assert env.engine.live_enabled and env.transport.posts == 0


@pytest.mark.parametrize("mode", ["proxy", "direct"])
def test_public_diagnostics_forward_explicit_proxy_and_ignore_system_environment(monkeypatch, mode):
    import httpx
    import websockets.asyncio.client

    calls = []

    class Client:
        def __init__(self, **options):
            calls.append(("http-options", options))

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def get(self, url):
            calls.append(("http", url))
            data = {"serverTime": 1800000000000} if "binance" in url else [] if "gamma" in url else 1800000000
            return httpx.Response(200, json=data, request=httpx.Request("GET", url))

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

    def connect(url, **options):
        calls.append(("ws-options", options))
        return Socket()

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    monkeypatch.setattr(websockets.asyncio.client, "connect", connect)
    value = profile(mode)
    results = asyncio.run(check_public_connections(value))
    assert len(results) == 5 and all(v["status"] == "ok" for v in results)
    assert [v for k, v in calls if k == "http-options"][0]["trust_env"] is False
    for kind, options in calls:
        if kind.endswith("options"):
            assert options["proxy"] == value["proxyUrl"]
    assert all("/balance" not in url and "/auth" not in url for kind, url in calls if kind == "http")


def test_public_diagnostic_failures_keep_channel_details_and_do_not_retry_accounts(monkeypatch):
    import httpx
    import websockets.asyncio.client

    class BadProxy:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def get(self, url):
            raise httpx.ConnectError("Fixture proxy connection refused")

    def bad_socket(*_, **__):
        raise OSError("Fixture WebSocket handshake blocked")

    monkeypatch.setattr(httpx, "AsyncClient", BadProxy)
    monkeypatch.setattr(websockets.asyncio.client, "connect", bad_socket)
    results = asyncio.run(check_public_connections(profile()))
    assert len(results) == 5 and all(v["status"] == "failed" for v in results)
    assert all("HTTP端口" in v["detail"] for v in results)


def test_http_diagnostic_really_routes_connect_requests_to_local_proxy(monkeypatch):
    import websockets.asyncio.client

    requested = []

    class Proxy(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_CONNECT(self):
            requested.append(self.path)
            # Never forward to the Internet; verify routing, then refuse the tunnel.
            self.send_response(502)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

    def offline_socket(*_, **__):
        raise OSError("Offline fixture")

    monkeypatch.setattr(websockets.asyncio.client, "connect", offline_socket)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        results = asyncio.run(check_public_connections(profile(proxy_url=f"http://127.0.0.1:{server.server_port}")))
        assert sorted(requested) == ["api.binance.com:443", "clob.polymarket.com:443", "gamma-api.polymarket.com:443"]
        assert len(results) == 5 and all(v["status"] == "failed" for v in results)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_network_http_save_draft_test_validation_csrf_and_persistence(env):
    async def checker(_):
        return [dict(id="fixture", label="Mock", status="ok", latencyMs=0, detail="offline")]

    settings = NetworkSettings(env.store, profile(), "default", True, checker=checker)
    env.engine.network_settings = settings
    server = make_server(env.engine, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"

    def post(path, value, token=None):
        request = Request(base + path, data=canonical(value), headers={"Content-Type": "application/json", "X-CSRF-Token": token or ""})
        with urlopen(request, timeout=3) as response:
            return json.load(response)

    try:
        with urlopen(base + "/api/state", timeout=3) as response:
            state = json.load(response)
        assert state["network"]["active"]["proxyUrl"] == DEFAULT_PROXY
        token = state["csrf"]
        with pytest.raises(HTTPError) as forbidden:
            post("/api/network", profile("direct"))
        assert forbidden.value.code == 400
        env.engine.live_enabled = True
        assert state['bookSavings'] is True
        with pytest.raises(HTTPError):
            post('/api/network/book-savings', dict(enabled=False))
        assert post('/api/network/book-savings', dict(enabled=False), token)['result']['enabled'] is False
        assert env.store.read()['bookSavings'] is False and env.engine.live_enabled
        with pytest.raises(HTTPError):
            post("/api/network", dict(mode="proxy", proxyUrl="http://user:password@localhost"), token)
        assert env.engine.live_enabled
        assert post("/api/network/test", profile("direct"), token)["result"]["saved"] is False
        settings.future.result(timeout=3)
        assert "networkConfig" not in env.store.read() and env.engine.live_enabled
        result = post("/api/network", profile("direct"), token)["result"]
        assert result["restartRequired"] and not env.engine.live_enabled
        assert env.store.read()["networkConfig"] == profile("direct")
        assert settings.active["proxyUrl"] == DEFAULT_PROXY
        assert env.transport.posts == 0
        env.store.verify_events()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_clock_success_and_retry_failure_have_visible_health(env, monkeypatch):
    feed = Feed(env.core, env.store)
    assert feed.snapshot()["feed"]["timeSync"]["status"] == "unsynced"

    import httpx

    def get(request):
        value = {"serverTime": now_us() // 1000} if "binance" in str(request.url) else now_us() // 1000000
        return httpx.Response(200, json=value)

    async def no_wait(_):
        pass

    monkeypatch.setattr(asyncio, "sleep", no_wait)
    async def clock():
        async with httpx.AsyncClient(transport=httpx.MockTransport(get)) as feed.http:
            await feed._clock()

    asyncio.run(clock())
    assert feed.health["clock_sync"]["status"] == "ready"

    async def retry():
        feed.stop_event = asyncio.Event()

        async def broken():
            feed.stop_event.set()
            raise ConnectionError("Fixture channel unavailable")

        await feed._retry("binance", broken)

    asyncio.run(retry())
    assert feed.health["binance"]["status"] == "reconnecting"
    assert "HTTP端口" not in feed.health["binance"]["error"]  # This fixture is direct.
    assert "无法建立网络连接" in feed.health["binance"]["error"]
