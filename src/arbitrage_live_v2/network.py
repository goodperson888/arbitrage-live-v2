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

DEFAULT_PROXY = "http://127.0.0.1:7890"


def profile(mode="proxy", proxy_url=DEFAULT_PROXY):
    return normalize(dict(mode=mode, proxyUrl=proxy_url if mode == "proxy" else None))


def normalize(value):
    if not isinstance(value, dict) or set(value) - {"version", "mode", "proxyUrl"}:
        raise Rejected("网络配置字段无效")
    if "version" in value and (type(value["version"]) is not int or value["version"] != 1):
        raise Rejected("不支持此网络配置版本")
    mode = value.get("mode")
    if not isinstance(mode, str) or mode not in {"proxy", "direct"}:
        raise Rejected("请选择HTTP代理或直连")
    raw = value.get("proxyUrl")
    if mode == "direct":
        if raw not in (None, ""):
            raise Rejected("直连模式无需填写代理地址")
        return dict(version=1, mode="direct", proxyUrl=None)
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
    return profile(), "default"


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

    proxy = value["proxyUrl"]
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
            async with connect(url, proxy=proxy, open_timeout=4, close_timeout=0.5):
                pass

        return await asyncio.gather(
            *(one(key, label, lambda url=url, valid=valid: http(url, valid)) for key, label, url, valid in http_targets),
            *(one(key, label, lambda url=url: websocket(url)) for key, label, url in ws_targets),
        )


class NetworkSettings:
    def __init__(self, store, active, source, public_enabled=False, *, checker=check_public_connections):
        self.store, self.active, self.source = store, normalize(active), source
        self.public_enabled, self.checker = public_enabled, checker
        self.lock = threading.RLock()
        self.restart_required = False
        self.pending = None
        self.switch_failed = False
        self.revision = 0
        self.diagnostic = None
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="v2-network-check")
        self.future = None

    def snapshot(self):
        # Acquire the durable-store lock before the settings lock everywhere.
        saved = self.store.read().get("networkConfig")
        with self.lock:
            return deepcopy(dict(version=1, active=self.active, saved=saved or self.active,
                                 source=self.source, startupOverride=self.source in {"cli", "environment"},
                                 publicEnabled=self.public_enabled, restartRequired=self.restart_required and not self.pending,
                                 applying=bool(self.pending),
                                 diagnostic=self.diagnostic))

    def save(self, value, *, hot=False):
        value = normalize(value)
        with self.store.transaction() as state:
            with self.lock:
                state["networkConfig"] = value
                changed = value != self.active or self.switch_failed
                self.pending = value if hot and changed else None
                self.store.event("NETWORK_CONFIG_SAVED", config=value, configHash=digest(value),
                                 restartRequired=changed and not hot, applying=bool(self.pending))
                self.restart_required = changed
        return self.snapshot()

    def applied(self):
        with self.store.transaction(), self.lock:
            self.store.event('NETWORK_CONFIG_APPLIED', configHash=digest(self.pending))
            self.active, self.source = self.pending, 'saved'
            self.revision += 1
            self.restart_required, self.pending, self.switch_failed = False, None, False

    def test(self, value):
        value = normalize(value)
        with self.lock:
            if self.future is not None and not self.future.done():
                raise Rejected("正在测试连接，请等待本次结果")
            self.diagnostic = dict(status="running", profile=value, startedUs=now_us(), finishedUs=None, results=[])

            def run():
                try:
                    results = asyncio.run(asyncio.wait_for(self.checker(value), timeout=8))
                    result = dict(status="passed" if results and all(r["status"] == "ok" for r in results) else "failed", results=results)
                except Exception as exc:
                    result = dict(status="failed", results=[], error=safe_error(exc) or type(exc).__name__)
                with self.lock:
                    self.diagnostic.update(result, finishedUs=now_us())

            self.future = self.pool.submit(run)
        return dict(queued=True, saved=False)

    def close(self):
        self.pool.shutdown(wait=True, cancel_futures=True)
