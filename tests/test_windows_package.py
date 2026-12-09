import hashlib
import importlib.util
import json
from pathlib import Path
import zipfile

import pytest

from arbitrage_live_v2 import cli


def builder():
    script = Path(__file__).resolve().parents[1] / "scripts/build_windows.py"
    spec = importlib.util.spec_from_file_location("v2_windows_builder", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_windows_archive_has_verified_manifest_and_external_checksum(tmp_path):
    folder = tmp_path / "ArbitrageLiveV2"
    folder.mkdir()
    payload = b"synthetic executable bytes"
    (folder / "ArbitrageLiveV2.exe").write_bytes(payload)
    manifest = dict(contents={"ArbitrageLiveV2.exe": hashlib.sha256(payload).hexdigest()})
    (folder / "manifest.json").write_text(json.dumps(manifest))
    output = tmp_path / "windows.zip"
    checksum = builder().archive_release(folder, output)
    assert checksum == hashlib.sha256(output.read_bytes()).hexdigest()
    assert output.with_suffix(".zip.sha256").read_text().split() == [checksum, output.name]
    with zipfile.ZipFile(output) as archive:
        assert archive.read("ArbitrageLiveV2/ArbitrageLiveV2.exe") == payload
    (folder / "ArbitrageLiveV2.exe").write_bytes(b"changed after verification")
    with pytest.raises(RuntimeError, match="changed"):
        builder().archive_release(folder, output)
    (folder / "unexpected.env").write_bytes(b"synthetic-only")
    with pytest.raises(RuntimeError, match="Unexpected"):
        builder().archive_release(folder, output)


def test_self_check_imports_packaged_dependencies_without_store_or_network(monkeypatch, capsys, tmp_path):
    import socket
    from polymarket import SecureClient

    monkeypatch.setattr(
        cli.Store, "__init__", lambda *a, **k: pytest.fail("self-check opened an account ledger")
    )
    monkeypatch.setattr(
        SecureClient, "_create", lambda *a, **k: pytest.fail("self-check created an account client")
    )
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: pytest.fail("self-check contacted network"))
    path = tmp_path / "unused-data"
    cli.main(["--self-check", "--data-dir", str(path)])
    result = json.loads(capsys.readouterr().out)
    assert result["offline"] and result["sdk"] == "0.21.0" and result["runtime"]["sourceHash"]
    assert result["clockPolicyVersion"] == 2 and result["automaticClockSelfCheck"] is True
    assert not path.exists()


def test_fixed_archive_overlays_program_without_overwriting_local_data(tmp_path):
    module = builder()
    assert module.WINDOWS_ARCHIVE_NAME == "arbitrage-live-v2-windows-x64.zip"
    stage = tmp_path / "build/ArbitrageLiveV2"
    stage.mkdir(parents=True)
    payload = b"new synthetic executable"
    (stage / "ArbitrageLiveV2.exe").write_bytes(payload)
    (stage / "manifest.json").write_text(json.dumps(dict(contents={"ArbitrageLiveV2.exe": hashlib.sha256(payload).hexdigest()})))
    output = tmp_path / module.WINDOWS_ARCHIVE_NAME
    module.archive_release(stage, output)
    installed = tmp_path / "installed/ArbitrageLiveV2"
    (installed / "data/v2").mkdir(parents=True)
    marker = installed / "data/v2/config-and-ledger.fixture"
    marker.write_bytes(b"existing synthetic configuration and ledger")
    (installed / "ArbitrageLiveV2.exe").write_bytes(b"previous program")
    with zipfile.ZipFile(output) as archive:
        assert {n.split('/')[0] for n in archive.namelist()} == {"ArbitrageLiveV2"}
        archive.extractall(installed.parent)
    assert marker.read_bytes() == b"existing synthetic configuration and ledger"
    assert (installed / "ArbitrageLiveV2.exe").read_bytes() == payload
    (stage / "data").mkdir()
    (stage / "data/accidental-ledger").write_bytes(b"synthetic-only")
    with pytest.raises(RuntimeError, match="User data"):
        module.archive_release(stage, output)
