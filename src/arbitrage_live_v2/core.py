from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

from . import __version__
from .common import Rejected, digest, reject_secrets, strict_json


def entry_time(spec, market, now):
    if spec['mode'] == 't121':
        from arb_research.portable_strategy import t121
        return t121.entry_time(market, now)
    remaining = market['endUs'] - now
    minimum = spec['minRemaining'] * 1_000_000
    return 0 < remaining <= spec['maxRemaining'] * 1_000_000 and remaining >= minimum


class PortableCore:
    """No strategy logic lives here. Only the paper-owned package is imported."""

    def __init__(self, directory: Path | None = None):
        root = Path(__file__).resolve().parents[2]
        requested = directory or os.environ.get("ARB_V2_CORE_DIR")
        candidates = [
            root / "vendor/arb_research/portable_strategy",
            Path(__file__).parent.parent / "arb_research/portable_strategy",
            root.parent / "arbitrage-research/src/arb_research/portable_strategy",
        ]
        from .edition import PUBLIC_KEYS
        if PUBLIC_KEYS is not None:
            candidates = [Path(__file__).parent.parent / 'arb_research/portable_strategy']
        elif requested:
            candidates = [requested]
        self.directory = next((Path(p).resolve() for p in candidates if p and Path(p).is_dir()), None)
        self.error = None
        self.descriptor = None
        self.descriptors = {}
        self.bundle = self.runtime = None
        if self.directory is None:
            self.error = "共享 portable_strategy 尚未交付；导入、启动均不可用"
            return
        # Import its real namespace and nothing from the research application or its services.
        # A development checkout is read-only to this host, including Python cache files.
        sys.dont_write_bytecode = True
        sys.path.insert(0, str(self.directory.parent.parent))
        try:
            self.bundle = importlib.import_module("arb_research.portable_strategy.bundle")
            self.runtime = importlib.import_module("arb_research.portable_strategy.runtime")
            loaded = Path(self.runtime.__file__).resolve().parent
            if loaded != self.directory:
                raise Rejected("共享核心路径冲突，请使用独立进程")
            self.descriptor = self.bundle.runtime_descriptor()
            self.t121 = importlib.import_module('arb_research.portable_strategy.t121')
            self.t121_bundle = importlib.import_module('arb_research.portable_strategy.t121_bundle')
            self.descriptors = dict(inventory=self.descriptor, t121=self.t121_bundle.runtime_descriptor())
            self.files = self.t121_bundle.HASHED_RUNTIME_FILES
        except Exception as exc:
            self.error = f"共享核心加载失败：{type(exc).__name__}"

    def require(self):
        if self.error:
            raise Rejected(self.error)
        try:
            current = self.t121_bundle.runtime_descriptor()  # includes all seven inventory files
        except OSError:
            raise Rejected("共享核心文件不可读；保留账本并停止新增交易") from None
        if self.descriptors['t121'] != current:
            raise Rejected("共享核心在进程运行时发生变化，请重新启动并校验策略包")

    def validate(self, raw: bytes):
        self.require()
        value = strict_json(raw)
        if not isinstance(value, dict):
            raise Rejected("策略包必须是对象")
        reject_secrets(value)
        if value.get('packageType') == 'arbitrage.paper.t121':
            raise Rejected('这是旧版 T121 纸上规则文件，请在新版纸上策略详情中重新选择“导出实盘策略包”。')
        # The shared validator is authoritative for runtime/sourceHash and definition boundaries.
        try:
            self.t121_bundle.validate_bundle(value)
        except Exception as exc:
            raise Rejected(f"共享契约校验失败：{type(exc).__name__}: {str(exc)[:180]}") from None
        return value

    def runtime_for(self, spec):
        return self.t121 if spec['mode'] == 't121' else self.runtime

    def probe(self, spec, *args, **kwargs):
        self.require()
        return self.runtime_for(spec).probe(spec, *args, **kwargs)

    def decide(self, account, spec, *args, **kwargs):
        self.require()
        return self.runtime_for(spec).decide(account, spec, *args, **kwargs)

    def data_status(self, spec, market, feed, data, now, account=None):
        """Inspect input availability using shared selectors, without judging a signal."""
        self.require()
        if not market:
            return dict(ready=False, message="等待当前市场后核对策略数据")
        if feed.get('candles', {}).get('blocked'):
            return dict(ready=False, message='已收盘分钟线不连续，等待自动补齐后复核指标')
        if spec['mode'] == 't121':
            window = (account or {}).get('window')
            if window and window['targetStartUs'] <= now < window['expiresUs']:
                return dict(ready=True, message='已锁定 T121 方向窗口；本场新信号不改变原方向')
            buffer = data.get('t121')
            bars, ready, count = buffer.history(market['startUs']) if buffer else ([], 0, 0)
            if not bars:
                return dict(ready=False, message=f'等待含 BTC 成交量的连续已收盘分钟线（{count}/105）')
            if now < ready:
                return dict(ready=False, message='等待 T121 开场发布延迟及真实收线时间')
            return dict(ready=True, message='T121 已具备连续 105 根量价分钟线（21 根五分钟线）')
        signals = importlib.import_module("arb_research.portable_strategy.signals")
        if spec["mode"] in {"window", "engulfing"}:
            count = 2 if spec["mode"] == "engulfing" else spec["threshold"] + 1
            bars = data.get("five", {})
            window = (account or {}).get("window")
            for offset in range(1, count + 1):
                bar = bars.get(str(market["startUs"] - offset * signals.ROUND))
                if (not window or now >= window["expiresUs"]) and (not bar or bar["receivedUs"] > now):
                    return dict(ready=False, message=f"等待策略需要的最近{count}根已收盘五分钟K线")
        else:
            row = signals.trend_row(spec, data, now)
            if row is None:
                return dict(ready=False, message="等待新鲜已收盘指标；连接成功不代表预热完成")
            if spec["mode"] == "C" and signals.trend_row(spec, data, now, timeframe=1) is None:
                return dict(ready=False, message="等待新鲜一分钟已收盘指标")
            if spec["mode"] not in {"P", "F", "S1", "C"}:
                anchor = feed.get("opens", {}).get(str(market["startUs"]))
                if not anchor or anchor["receivedUs"] > now:
                    return dict(ready=False, message="等待本场精确开盘价；不以启动时价格代替")
                if not row.get("atr") or row["atr"] <= 0:
                    return dict(ready=False, message="等待ATR指标预热完成")
        if spec.get("emaMinutes") and signals.row_at(
            data.get("ema", {}).get(str(spec["emaMinutes"]), []), now
        ) is None:
            return dict(ready=False, message="等待EMA过滤所需的已收盘指标")
        return dict(ready=True, message="策略需要的已收盘数据已具备；入场方向与信号仍由共享核心判断")

    @property
    def status(self):
        error = self.error
        if not error:
            try:
                self.require()
            except Rejected as exc:
                error = str(exc)
        return dict(
            ready=not error,
            error=error,
            path=str(self.directory) if self.directory else None,
            runtime=self.descriptor,
            runtimes=self.descriptors,
            host=__version__,
            contract="strategy_bundle_v1",
        )


def run_config_hash(bundle, config):
    from .liquidity_guard import policy
    return digest(
        dict(
            contentHash=bundle["contentHash"],
            overrides=config,
            execution=dict(orderDelayUs=0, feeSource="venue", **policy(config, bundle)),
        )
    )
