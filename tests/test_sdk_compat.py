import hashlib
import importlib.metadata as metadata
import json
import sys

import pytest

from arbitrage_live_v2 import __version__, sdk_compat as sdk


@pytest.fixture(autouse=True)
def isolated_finder(monkeypatch):
    monkeypatch.setattr(sys, "meta_path", list(sys.meta_path))
    monkeypatch.setattr(sdk, "_finder", None)
    sdk._verified_distribution.cache_clear()
    yield
    sdk._verified_distribution.cache_clear()


@pytest.fixture
def frozen(tmp_path, monkeypatch):
    root = tmp_path / "ArbitrageLiveV2"
    runtime = root / "_internal"
    dist = runtime / "polymarket_client-0.22.0.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: polymarket-client\nVersion: 0.22.0\n")
    (runtime / "polymarket").mkdir()
    (runtime / "polymarket/__init__.py").write_text("# synthetic SDK code; never imported\n")
    exe = root / "ArbitrageLiveV2.exe"
    exe.write_bytes(b"synthetic executable, no account code")
    manifest = dict(application="arbitrage-live-v2", version=__version__, platform="windows-x64",
                    contents={p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                              for p in root.rglob("*") if p.is_file()})
    (root / "manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(sys, "_MEIPASS", str(runtime), raising=False)
    return root, runtime, manifest


def test_overlay_legacy_metadata_cannot_override_verified_new_sdk(frozen):
    root, runtime, _ = frozen
    old = runtime / "polymarket_client-0.21.0.dist-info"
    old.mkdir()
    content = "Metadata-Version: 2.1\nName: polymarket-client\nVersion: 0.21.0\n"
    (old / "METADATA").write_text(content)
    # Discovery order differs across filesystems. Reproduce the failing old-first order.
    legacy = sdk._FrozenMetadataFinder(metadata.PathDistribution(old))
    sys.meta_path.insert(0, legacy)
    assert metadata.version("polymarket-client") == "0.21.0"
    assert sdk.require() == "0.22.0"
    assert metadata.version("polymarket-client") == "0.22.0"
    assert metadata.version("pytest")
    assert sdk.status()["ignoredMetadataVersions"] == ["0.21.0"]
    assert (old / "METADATA").read_text() == content
    assert not (root / "data").exists()


@pytest.mark.parametrize("mutation", ["sdk", "exe", "missing_metadata", "old_manifest", "wrong_name", "runtime"])
def test_mixed_or_incomplete_frozen_runtime_is_rejected(frozen, monkeypatch, mutation):
    root, runtime, manifest = frozen
    if mutation == "sdk":
        (runtime / "polymarket/__init__.py").write_text("# old SDK\n")
    elif mutation == "exe":
        (root / "ArbitrageLiveV2.exe").write_bytes(b"another executable")
    elif mutation == "missing_metadata":
        (runtime / "polymarket_client-0.22.0.dist-info/METADATA").unlink()
    elif mutation == "old_manifest":
        manifest["version"] = "0.2.7"
        (root / "manifest.json").write_text(json.dumps(manifest))
    elif mutation == "wrong_name":
        path = runtime / "polymarket_client-0.22.0.dist-info/METADATA"
        path.write_text("Name: other-package\nVersion: 0.22.0\n")
        manifest["contents"][path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
        (root / "manifest.json").write_text(json.dumps(manifest))
    else:
        monkeypatch.setattr(sys, "_MEIPASS", str(root))
    with pytest.raises(sdk.SdkError, match="清单不一致"):
        sdk.require()
    assert sdk.status()["ready"] is False
    assert sdk._finder is None


@pytest.mark.parametrize("version", ["0.21.0", None])
def test_source_environment_reports_actual_or_missing_version_without_override(monkeypatch, version):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    def installed(name):
        if version is None:
            raise metadata.PackageNotFoundError(name)
        return version
    monkeypatch.setattr(metadata, "version", installed)
    with pytest.raises(sdk.SdkError, match="当前检测到0.21.0" if version else "未找到实盘依赖"):
        sdk.require()
    assert sdk._finder is None
