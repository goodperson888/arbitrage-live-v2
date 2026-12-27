"""Disposable macOS keychain and offline desktop lifecycle checks."""

import ctypes as c
import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS Security.framework")


def test_mac_vault_relaunch_lock_different_device_and_missing_key(tmp_path):
    from arbitrage_live_v2.mac_vault import Keychain, MacVault
    from arbitrage_live_v2.entitlement import License, enc

    secret = os.urandom(32)
    ref = c.c_void_p()
    api = c.CDLL("/System/Library/Frameworks/Security.framework/Security")
    keyfile = tmp_path / "sandbox.keychain"
    assert api.SecKeychainCreate(os.fsencode(keyfile), len(secret), secret, False, None, c.byref(ref)) == 0
    try:
        public = {"licensePublic": enc(os.urandom(32))}
        name = os.urandom(8).hex().encode()

        def load(label=name):
            return MacVault(public, directory=tmp_path, keychain=Keychain(label, ref.value))

        first = load()
        device = License(public, first).pub
        first.write("fixture", 8123456)
        assert b"fixture" not in first.path.read_bytes()
        with pytest.raises(RuntimeError, match="已运行"):
            load()
        first.lock.close()
        second = load()
        assert second.read() == dict(device=first.read()["device"], code="fixture", high=8123456)
        second.write(None, 8123456)
        assert License(public, second).pub == device
        second.lock.close()
        original = first.path.read_bytes()
        with (
            patch("arbitrage_live_v2.mac_vault.machine_id", return_value=b"other mac"),
            pytest.raises(RuntimeError),
        ):
            load()
        with pytest.raises(RuntimeError):
            load(b"not-the-same-key")
        assert first.path.read_bytes() == original
        (first.home / "ledger").mkdir()
        first.path.unlink()
        with pytest.raises(RuntimeError):
            load()
    finally:
        assert api.SecKeychainDelete(ref) == 0


def test_launcher_sleep_and_pipe_loss_revoke_live():
    from arbitrage_live_v2.mac_desktop import Desktop

    events = []

    def pause(reason):
        engine.live_enabled = False
        events.append(reason)

    engine = SimpleNamespace(allow_live=True, live_enabled=True, pause=pause, lock=threading.RLock())
    desktop = Desktop()
    stop = threading.Event()
    reader, writer = os.pipe()
    desktop.attach(engine, stop, reader)
    try:
        for command, allowed in [(b"S", False), (b"W", True)]:
            count = len(events)
            os.write(writer, command)
            until = time.monotonic() + 2
            while len(events) == count or engine.allow_live != allowed:
                assert time.monotonic() < until
                time.sleep(0.005)
            assert not engine.live_enabled
        engine.live_enabled = True
    finally:
        os.close(writer)
        assert stop.wait(2)
        desktop.close()
        os.close(reader)
    assert not engine.allow_live and not engine.live_enabled


def test_normal_mac_launch_and_restart_request_feeds_without_trading(tmp_path, monkeypatch):
    """Use the production host/CLI defaults with a stopped worker and disposable store."""
    import runpy
    from pathlib import Path
    from arbitrage_live_v2 import cli, edition, system_proxy
    from arbitrage_live_v2.transport import VenueTransport

    host = Path(__file__).resolve().parents[1] / 'packaging/mac/host.py'
    with patch.object(edition, 'PUBLIC_KEYS', {'test': True}):
        launch = runpy.run_path(str(host))['launch']
    monkeypatch.setattr(sys, 'argv', [str(host)])
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('ARB_V2_PROXY', raising=False)
    monkeypatch.setattr(system_proxy, 'system_address', lambda: None)
    monkeypatch.setattr(cli, 'VenueTransport', lambda **kw: VenueTransport(environ={}, **kw))
    monkeypatch.setattr(cli.signal, 'signal', lambda *_: None)
    seen = []

    def inspect(worker):
        engine = worker.engine
        seen.append((worker.network, engine.allow_live, engine.live_enabled, engine.transport.connected))
        assert engine.manual_authorized is None and not engine.store.read()['orders']

    monkeypatch.setattr(cli.Worker, 'start', inspect)
    monkeypatch.setattr('arbitrage_live_v2.mac_desktop.Desktop.attach', lambda self, engine, stop: stop.set())
    monkeypatch.setattr('arbitrage_live_v2.mac_desktop.Desktop.close', lambda self: None)
    old_mask = os.umask(0o077)
    try:
        launch()
        launch()
    finally:
        os.umask(old_mask)
    assert seen == [(True, True, False, False)] * 2
