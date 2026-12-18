from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

from . import __version__
from .common import Rejected, digest, reject_secrets, strict_json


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
        if requested:
            candidates = [requested]
        self.directory = next((Path(p).resolve() for p in candidates if p and Path(p).is_dir()), None)
        self.error = None
        self.descriptor = None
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
        except Exception as exc:
            self.error = f"共享核心加载失败：{type(exc).__name__}"

    def require(self):
        if self.error:
            raise Rejected(self.error)
        try:
            current = self.bundle.runtime_descriptor()
        except OSError:
            raise Rejected("共享核心文件不可读；保留账本并停止新增交易") from None
        if self.descriptor != current:
            raise Rejected("共享核心在进程运行时发生变化，请重新启动并校验策略包")

    def validate(self, raw: bytes):
        self.require()
        value = strict_json(raw)
        if not isinstance(value, dict):
            raise Rejected("策略包必须是对象")
        reject_secrets(value)
        # The shared validator is authoritative for runtime/sourceHash and definition boundaries.
        try:
            self.bundle.validate_bundle(value)
        except Exception as exc:
            raise Rejected(f"共享契约校验失败：{type(exc).__name__}: {str(exc)[:180]}") from None
        return value

    def probe(self, *args, **kwargs):
        self.require()
        return self.runtime.probe(*args, **kwargs)

    def decide(self, *args, **kwargs):
        self.require()
        return self.runtime.decide(*args, **kwargs)

    def data_status(self, spec, market, feed, data, now, account=None):
        """Inspect input availability using shared selectors, without judging a signal."""
        self.require()
        if not market:
            return dict(ready=False, message="等待当前市场后核对策略数据")
        if feed.get('candles', {}).get('blocked'):
            return dict(ready=False, message='已收盘分钟线不连续，等待自动补齐后复核指标')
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
            host=__version__,
            contract="strategy_bundle_v1",
        )


def run_config_hash(bundle, config):
    from .liquidity_guard import policy
    return digest(
        dict(
            contentHash=bundle["contentHash"],
            overrides=config,
            execution=dict(orderDelayUs=0, feeSource="venue", **policy(config)),
        )
    )
