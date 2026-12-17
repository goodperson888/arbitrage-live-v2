from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
import threading
import time
from pathlib import Path

from . import runtime_errors
from .common import safe_error
from .core import PortableCore
from .engine import Engine, UNRESOLVED
from .marketdata import Feed
from .network import NetworkSettings, startup
from .server import make_server
from .store import Store
from .transport import VenueTransport


class Worker:
    def __init__(self, engine, feed, network=False):
        self.engine, self.feed, self.network = engine, feed, network
        self.stop = threading.Event()
        self.loop = None
        self.threads = []
        self.decision_thread = self.network_thread = None
        self.last_decision_ns = None
        engine.worker_monitor = self.health

    def health(self):
        recent = self.last_decision_ns is not None and 0 <= time.monotonic_ns() - self.last_decision_ns <= 3_000_000_000
        alive = self.decision_thread is not None and self.decision_thread.is_alive()
        network_alive = not self.network or self.network_thread is not None and self.network_thread.is_alive()
        ready = bool(recent and alive and network_alive and not self.stop.is_set())
        return dict(ready=ready, message="执行循环与行情线程运行正常" if ready else
                    "执行循环尚未就绪、已停止或超过3秒无响应；暂停新增交易")

    def start(self):
        def network():
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            try:
                self.loop.run_until_complete(self.feed.run())
            except Exception as exc:
                runtime_errors.capture(self.engine.store, 'feed', exc)
                raise
            finally:
                self.loop.close()

        def decisions():
            last_wallet = last_reconcile = last_prewarm = 0
            warmed_market = None
            while not self.stop.is_set():
                try:
                    if self.engine.tick():
                        if self.engine.core.status["ready"]:
                            self.engine.error = None
                        self.last_decision_ns = time.monotonic_ns()
                    now = time.monotonic_ns() // 1000
                    state = self.engine.store.read()
                    setup_idle = self.engine.account_setup.status["status"] != "running"
                    market = state.get("market")
                    market_id = market.get("conditionId") if market else None
                    if (self.network and setup_idle and market_id
                            and hasattr(type(self.engine.transport), "warm_market")
                            and (market_id != warmed_market or now-last_prewarm > 15_000_000)):
                        self.engine.enqueue("prewarm")
                        warmed_market, last_prewarm = market_id, now
                    if (setup_idle and now - last_wallet > 5_000_000 and
                            (self.engine.transport.connected or self.engine.account_health.retry_initial_connection())):
                        self.engine.enqueue("wallet")
                        last_wallet = now
                    if self.engine.transport.connected and now - last_reconcile > 2000000:
                        for order in state["orders"].values():
                            if order["status"] in UNRESOLVED - {"INTENT", "PREPARED", "SUBMITTING"}:
                                self.engine.enqueue("reconcile", order["id"])
                        last_reconcile = now
                except Exception as exc:
                    runtime_errors.capture(self.engine.store, 'decision', exc)
                    error = safe_error(exc)
                    if error != self.engine.error:
                        self.engine.error = error
                        self.engine.pause(error)
                self.stop.wait(0.1)

        if self.network:
            self.network_thread = threading.Thread(target=network, name="v2-feeds", daemon=True)
            self.threads.append(self.network_thread)
        self.decision_thread = threading.Thread(target=decisions, name="v2-decisions", daemon=True)
        self.threads.append(self.decision_thread)
        for thread in self.threads:
            thread.start()

    def close(self):
        self.stop.set()
        if self.loop and self.loop.is_running() and self.feed.stop_event:
            self.loop.call_soon_threadsafe(self.feed.stop_event.set)
        for thread in self.threads:
            thread.join(timeout=12)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Independent V2 strategy execution console")
    parser.add_argument("--port", type=int, default=8782)
    default_home = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path.cwd()
    parser.add_argument("--data-dir", type=Path, default=default_home / "data/v2")
    parser.add_argument(
        "--self-check", action="store_true", help="verify the distribution without network or accounts"
    )
    parser.add_argument(
        "--open-browser", action="store_true", help="open this console in the default browser"
    )
    parser.add_argument("--core-dir", type=Path)
    parser.add_argument("--network", action="store_true", help="connect public read-only feeds")
    parser.add_argument(
        "--allow-live", action="store_true", help="allow explicit UI activation of real orders"
    )
    proxy_options = parser.add_mutually_exclusive_group()
    proxy_options.add_argument("--proxy", default=None, help="override saved local HTTP(S) proxy")
    proxy_options.add_argument("--no-proxy", action="store_true", help="connect directly")
    args = parser.parse_args(argv)
    if args.self_check:
        import json
        from .credential_bootstrap import BootstrapError
        from .healthcheck import check

        try:
            result = check()
        except BootstrapError as exc:
            # ASCII JSON also survives legacy Windows console code pages. Only
            # application-authored SDK errors are exported; provider errors are not.
            print(json.dumps(dict(offline=True, ok=False, error=dict(
                code="SDK_DEPENDENCY_UNAVAILABLE", message=str(exc))), sort_keys=True), flush=True)
            raise SystemExit(1) from None
        print(json.dumps(result, sort_keys=True), flush=True)
        return
    if args.allow_live and not args.network:
        parser.error("--allow-live requires --network")
    store = Store(args.data_dir)
    try:
        network_profile, network_source = startup(store, cli_proxy=args.proxy, direct=args.no_proxy, environ=os.environ)
    except ValueError as exc:
        store.close()
        parser.error(str(exc))
    args.proxy = network_profile["proxyUrl"]
    core = PortableCore(args.core_dir)
    feed = Feed(core, store, proxy=args.proxy)
    transport = VenueTransport(proxy=args.proxy, clock=feed.now_us, traffic=feed.traffic)
    engine = Engine(store, core, feed, transport=transport, allow_live=args.allow_live)
    engine.network_settings = NetworkSettings(store, network_profile, network_source, args.network)
    server = make_server(engine, port=args.port)
    worker = Worker(engine, feed, network=args.network)
    stop = threading.Event()

    def stopping(*_):
        stop.set()

    signal.signal(signal.SIGINT, stopping)
    signal.signal(signal.SIGTERM, stopping)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, stopping)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    thread.start()
    print(
        f"V2 console: http://127.0.0.1:{server.server_port} | observe | public network={args.network}",
        flush=True,
    )
    if args.open_browser:
        import webbrowser

        webbrowser.open(f"http://127.0.0.1:{server.server_port}")
    try:
        next_save = time.monotonic() + 60
        while not stop.wait(0.5):
            if time.monotonic() >= next_save:
                feed.traffic.save()
                next_save = time.monotonic() + 60
    finally:
        engine.live_enabled = False
        server.shutdown()
        server.server_close()
        worker.close()
        engine.close()
        feed.traffic.save()
        store.close()


if __name__ == "__main__":
    main()
