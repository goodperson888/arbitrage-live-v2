"""Pin frozen SDK metadata to the verified application, including overlay upgrades.

No credentials, account clients, network calls, file deletion or SDK code patches.
Only this process's named metadata lookup is routed to its verified distribution.
"""

from __future__ import annotations

from functools import lru_cache
import hashlib
import importlib.metadata as metadata
import json
from pathlib import Path
import re
import sys

from . import __version__
from .common import Rejected

VERSION = "0.22.0"
NAME = "polymarket-client"
POLICY_VERSION = 1
_finder = None


class SdkError(Rejected):
    pass


def _normalize(value):
    return re.sub(r"[-_.]+", "-", value).lower()


class _FrozenMetadataFinder:
    def __init__(self, distribution):
        self.distribution = distribution

    def find_spec(self, fullname, path=None, target=None):
        return None  # Module imports keep their original frozen loader.

    def find_distributions(self, context):
        if context.name and _normalize(context.name) == NAME:
            return iter((self.distribution,))
        return iter(())


@lru_cache(maxsize=1)
def _verified_distribution(executable, runtime):
    exe, runtime = Path(executable), Path(runtime)
    home = exe.parent
    try:
        if runtime.resolve() != (home / "_internal").resolve():
            raise ValueError("runtime")
        manifest = json.loads((home / "manifest.json").read_bytes())
        if (manifest.get("application") != "arbitrage-live-v2" or
                manifest.get("version") != __version__ or manifest.get("platform") != (
                    "macos-arm64" if sys.platform == "darwin" and exe.name == "AV2Host" else "windows-x64")):
            raise ValueError("manifest")
        entries = manifest["contents"]
        prefix = f"_internal/polymarket_client-{VERSION}.dist-info/"
        selected = {name: sha for name, sha in entries.items()
                    if name.startswith((prefix, "_internal/polymarket/"))}
        if (prefix + "METADATA" not in selected or
                "_internal/polymarket/__init__.py" not in selected or exe.name not in entries):
            raise ValueError("contents")
        selected[exe.name] = entries[exe.name]
        for name, expected in selected.items():
            path = home / name
            if not path.resolve().is_relative_to(home.resolve()):
                raise ValueError("path")
            if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                raise ValueError("hash")
        distribution = metadata.PathDistribution(runtime / f"polymarket_client-{VERSION}.dist-info")
        if distribution.version != VERSION or _normalize(distribution.metadata["Name"]) != NAME:
            raise ValueError("metadata")
        return distribution
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise SdkError("实盘依赖文件与本版本清单不一致；请退出程序，将完整安装包解压到新文件夹，"
                       "再复制原data目录后启动。无需修改密钥或账户地址") from None


def _prepare():
    global _finder
    if not getattr(sys, "frozen", False):
        return
    distribution = _verified_distribution(sys.executable, getattr(sys, "_MEIPASS", ""))
    if _finder is None or _finder.distribution != distribution or _finder not in sys.meta_path:
        if _finder in sys.meta_path:
            sys.meta_path.remove(_finder)
        _finder = _FrozenMetadataFinder(distribution)
        sys.meta_path.insert(0, _finder)


def _public_version(value):
    return value if isinstance(value, str) and re.fullmatch(r"\d{1,4}\.\d{1,4}\.\d{1,4}", value) else "未知版本"


def require():
    _prepare()
    try:
        installed = metadata.version(NAME)
    except metadata.PackageNotFoundError:
        raise SdkError(f"本机未找到实盘依赖 {NAME}=={VERSION}；请使用完整Windows安装包，"
                       "源码运行请在实际启动环境安装requirements-live.lock") from None
    if installed != VERSION:
        raise SdkError(f"实盘依赖版本不符：当前检测到{_public_version(installed)}，需要{VERSION}；"
                       "请退出程序，将完整安装包解压到新文件夹并复制原data目录，勿只替换exe")
    return installed


def status():
    try:
        installed = require()
        residual = []
        if getattr(sys, "frozen", False):
            for path in Path(sys._MEIPASS).glob("polymarket_client-*.dist-info"):
                match = re.fullmatch(r"polymarket_client-(\d+\.\d+\.\d+)\.dist-info", path.name)
                if match and match[1] != VERSION:
                    residual.append(match[1])
        return dict(policyVersion=POLICY_VERSION, requiredVersion=VERSION, version=installed,
                    ready=True, ignoredMetadataVersions=sorted(set(residual)),
                    source="verified-frozen-manifest" if getattr(sys, "frozen", False) else "python-environment")
    except SdkError as exc:
        return dict(policyVersion=POLICY_VERSION, requiredVersion=VERSION, ready=False, message=str(exc))
