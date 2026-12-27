"""Local-only connection preferences and bounded, unauthenticated diagnostics."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import re
import threading
import time
from urllib.parse import urlsplit, urlunsplit

from .common import Rejected, digest, now_us, safe_error
from .feed_health import failure_info
from . import runtime_errors, system_proxy

# Internal sentinel: never pass an unresolved automatic route as None (= direct).
BLOCKED = 'blocked://system-proxy'
MISSING = '原系统代理已消失，已暂停连接，不会自动直连。请恢复系统代理，或明确选择直连并保存。'


def websocket_tls(proxy):
    import ssl
    import certifi
    # Use the same shipped roots as HTTPX, including when the OS has no default CA file.
    options = dict(ssl=ssl.create_default_context(cafile=certifi.where()))
    if proxy and proxy.startswith('https://'):
        options['proxy_ssl'] = ssl.create_default_context(cafile=certifi.where())
    return options


def route_url(route):
    return BLOCKED if route['mode'] == 'auto' else route['proxyUrl']


def detect():
    try:
        address = system_proxy.system_address()
        return (profile(proxy_url=address) if address is not None else profile('direct')), None
    except Rejected as exc:
        return profile('auto'), str(exc)
    except Exception:
        return profile('auto'), system_proxy.INVALID


DEFAULT_PROXY = "http://127.0.0.1:7890"


def profile(mode="proxy", proxy_url=DEFAULT_PROXY):
    return normalize(dict(mode=mode, proxyUrl=proxy_url if mode == "proxy" else None))


def normalize(value):
    if not isinstance(value, dict) or set(value) - {"version", "mode", "proxyUrl"}:
        raise Rejected("网络配置字段无效")
    if "version" in value and (type(value["version"]) is not int or value["version"] != 1):
        raise Rejected("不支持此网络配置版本")
    mode = value.get("mode")
    if not isinstance(mode, str) or mode not in {"auto", "proxy", "direct"}:
        raise Rejected("请选择跟随系统、HTTP代理或直连")
    raw = value.get("proxyUrl")
    if mode != "proxy":
        if raw not in (None, ""):
            raise Rejected("仅手动代理模式可填写地址")
        return dict(version=1, mode=mode, proxyUrl=None)
    if not isinstance(raw, str) or not 1 <= len(raw) <= 512:
        raise Rejected("请填写HTTP代理地址，例如 http://127.0.0.1:7890")
    raw = raw.strip()
    try:
        parsed = urlsplit(raw)
        port, host = parsed.port, parsed.hostname
        valid = (
            parsed.scheme in {"http", "https"} and host and
            re.fullmatch(r"[A-Za-z0-9.:_-]+", host) and
            parsed.username is None and parsed.password is None and
            parsed.path in {"", "/"} and not parsed.query and not parsed.fragment and
            not any(ord(c) <= 32 or ord(c) >= 127 for c in raw) and
            (port is None or 1 <= port <= 65535)
        )
        if not valid:
            raise ValueError
    except ValueError:
        # Never echo an invalid URL: it could contain an accidentally pasted secret.
        raise Rejected("代理须为HTTP(S)地址，不能包含账号密码、路径或查询参数；请填写代理软件的HTTP端口") from None
    address = f"[{host}]" if ":" in host else host
    if port is not None:
        address += f":{port}"
    return dict(version=1, mode="proxy", proxyUrl=urlunsplit((parsed.scheme, address, "", "", "")))


def startup(store, *, cli_proxy=None, direct=False, environ=None):
    """Explicit CLI > dedicated environment > saved local profile > default."""
    if direct:
        return profile("direct"), "cli"
    if cli_proxy is not None:
        return profile(proxy_url=cli_proxy), "cli"
    if environ and environ.get("ARB_V2_PROXY"):
        return profile(proxy_url=environ["ARB_V2_PROXY"]), "environment"
    saved = store.read().get("networkConfig")
    if saved is not None:
        return normalize(saved), "saved"
    return profile("auto"), "default"


def connection_error(exc, proxy):
    """Useful network context without logging provider bodies or arbitrary exception text."""
    name = type(exc).__name__
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(exc, Rejected):
        message = safe_error(exc)
    elif type(status) is int:
        message = f"公开服务返回HTTP {status}" if status != 407 else "代理要求身份验证；当前仅支持无账号密码的HTTP代理"
    elif name == "ProxyError":
        message = "代理连接或隧道建立失败"
    elif isinstance(exc, TimeoutError) or "Timeout" in name:
        message = "连接或响应超时"
    elif isinstance(exc, (ConnectionError, OSError)) or name in {"ConnectError", "InvalidProxy"}:
        message = "无法建立网络连接"
    else:
        message = f"网络请求失败（{name}）"
    hint = "请确认本机代理已启动、HTTP端口正确且节点可访问该服务" if proxy else "请检查本机直连网络或改用HTTP代理"
    return f"{message}；{hint}"


async def check_public_connections(value):
    """Only fixed public endpoints; never construct or call an account transport."""
    import httpx
    from websockets.asyncio.client import connect

    proxy = route_url(value)
    if proxy == BLOCKED:
        raise Rejected(system_proxy.INVALID)
    http_targets = (
        ("clob", "Polymarket时钟", "https://clob.polymarket.com/time", lambda x: int(x) > 0),
        ("binance", "Binance时钟", "https://api.binance.com/api/v3/time", lambda x: int(x["serverTime"]) > 0),
        ("gamma", "市场查询", "https://gamma-api.polymarket.com/markets?limit=1", lambda x: isinstance(x, list)),
    )
    ws_targets = (
        ("clob_ws", "Polymarket盘口流握手", "wss://ws-subscriptions-clob.polymarket.com/ws/market"),
        ("binance_ws", "Binance行情流握手", "wss://stream.binance.com:9443/ws/btcusdt@trade"),
    )

    async def one(key, label, request):
        before = time.monotonic()
        try:
            await asyncio.wait_for(request(), timeout=6)
            return dict(id=key, label=label, status="ok", latencyMs=round((time.monotonic() - before) * 1000),
                        detail="公开接口已响应" if key not in {"clob_ws", "binance_ws"} else "握手成功；订阅与行情新鲜度仍看运行状态")
        except Exception as exc:
            return dict(id=key, label=label, status="failed", latencyMs=round((time.monotonic() - before) * 1000),
                        detail=connection_error(exc, proxy), **failure_info(exc))

    async with httpx.AsyncClient(proxy=proxy, timeout=4, follow_redirects=False, trust_env=False) as client:
        async def http(url, valid):
            response = await client.get(url)
            response.raise_for_status()
            if not valid(response.json()):
                raise Rejected("公开接口响应格式不匹配")

        async def websocket(url):
            async with connect(url, proxy=proxy, open_timeout=4, close_timeout=0.5, **websocket_tls(proxy)):
                pass

        return await asyncio.gather(
            *(one(key, label, lambda url=url, valid=valid: http(url, valid)) for key, label, url, valid in http_targets),
            *(one(key, label, lambda url=url: websocket(url)) for key, label, url in ws_targets),
        )


class NetworkSettings:
    def __init__(self, store, active, source, public_enabled=False, *, checker=check_public_connections):
        self.store, self.preference, self.source = store, normalize(active), source
        self.public_enabled, self.checker = public_enabled, checker
        self.lock = threading.RLock()
        self.active = self.preference
        self.system = None
        self.problem = None
        self.require_proxy = bool(store.read().get('autoProxyRequired'))
        if self.automatic:
            self.system, self.problem = detect()
            self.active, self.problem = self.resolve(self.system, self.problem)
            if self.active['mode'] == 'proxy' and not self.require_proxy:
                with store.transaction() as state:
                    state['autoProxyRequired'] = self.require_proxy = True
        self.restart_required = bool(self.problem)
        self.pending = None
        self.switch_failed = False
        self.resume_reads = False
        self.revision = 0
        self.generation = 0
        self.diagnostic = None
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="v2-network-check")
        self.future = None

    @property
    def automatic(self):
        return self.preference['mode'] == 'auto'

    def resolve(self, route, problem):
        if self.require_proxy and route['mode'] == 'direct':
            return profile('auto'), MISSING
        return route, problem

    def snapshot(self):
        # Acquire the durable-store lock before the settings lock everywhere.
        saved = self.store.read().get("networkConfig")
        with self.lock:
            return deepcopy(dict(version=1, active=self.active, saved=saved or self.preference,
                                 automatic=self.automatic, system=self.system, problem=self.problem,
                                 source=self.source, startupOverride=self.source in {"cli", "environment"},
                                 publicEnabled=self.public_enabled,
                                 restartRequired=self.restart_required and not self.pending and (not self.problem or self.switch_failed
                                     or (saved is not None and saved != self.preference)),
                                 applying=bool(self.pending), diagnostic=self.diagnostic))

    def save(self, value, *, hot=False, detected=None):
        value = normalize(value)
        automatic = value['mode'] == 'auto'
        route, problem = (detected or detect()) if automatic else (value, None)
        if problem:
            raise Rejected(problem)
        if automatic and self.require_proxy and route['mode'] == 'direct':
            raise Rejected(MISSING)
        with self.store.transaction() as state:
            with self.lock:
                state['networkConfig'] = value
                state['autoProxyRequired'] = automatic and route['mode'] == 'proxy'
                changed = route != self.active or self.switch_failed or value != self.preference
                self.generation += 1
                if hot:
                    self.preference, self.problem = value, None
                    self.system = route if automatic else None
                    self.require_proxy = state['autoProxyRequired']
                    self.source = 'saved'
                self.pending = route if hot and changed else None
                self.store.event('NETWORK_CONFIG_SAVED', config=value, configHash=digest(value),
                                 restartRequired=changed and not hot, applying=bool(self.pending))
                self.restart_required = changed or bool(self.problem)
        return self.snapshot()

    def stage_system(self, route, problem):
        # Called under the engine lock only after revoking trading permission.
        with self.store.transaction() as state, self.lock:
            self.generation += 1
            self.problem = problem
            self.pending = route
            self.restart_required = True
            if route['mode'] == 'proxy':
                state['autoProxyRequired'] = self.require_proxy = True
            self.store.event('SYSTEM_PROXY_CHANGED', mode=route['mode'], blocked=bool(problem),
                             configHash=digest(route))

    def applied(self):
        with self.store.transaction(), self.lock:
            self.store.event('NETWORK_CONFIG_APPLIED', configHash=digest(self.pending))
            self.active = self.pending
            self.revision += 1
            self.restart_required, self.pending, self.switch_failed = bool(self.problem), None, False

    def test(self, value):
        value = normalize(value)
        with self.lock:
            if self.future is not None and not self.future.done():
                raise Rejected('正在测试连接，请等待本次结果')
            self.diagnostic = dict(status='running', profile=value, startedUs=now_us(), finishedUs=None, results=[])

            def run():
                try:
                    route = value
                    if value['mode'] == 'auto':
                        route, problem = detect()
                        with self.lock:
                            route, problem = self.resolve(route, problem)
                            self.diagnostic.update(profile=route, automatic=True)
                        if problem:
                            raise Rejected(problem)
                    results = asyncio.run(asyncio.wait_for(self.checker(route), timeout=8))
                    result = dict(status='passed' if results and all(r['status'] == 'ok' for r in results)
                                  else 'failed', results=results)
                except Exception as exc:
                    runtime_errors.capture(self.store, 'diagnostics', exc)
                    if isinstance(exc, FileNotFoundError):
                        error = '本地安全连接初始化失败：缺少运行文件，请重新安装完整客户端。尚未完成网络检测。'
                    elif isinstance(exc, Rejected):
                        error = str(exc)
                    elif isinstance(exc, TimeoutError):
                        error = '公开连接测试超时，请重试。'
                    else:
                        error = '连接检测初始化失败：' + safe_error(exc)
                    result = dict(status='failed', results=[], error=error,
                                  failureStage='initialization' if isinstance(exc, FileNotFoundError) else 'diagnostic')
                with self.lock:
                    self.diagnostic.update(result, finishedUs=now_us())

            self.future = self.pool.submit(run)
        return dict(queued=True, saved=False)

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)
