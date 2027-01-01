"""Synthetic credentials, temporary ledger, disposable OS protection only."""

import ctypes as c
import os
import socket
import sys

import pytest
from eth_account import Account

from arbitrage_live_v2.account_memory import AccountMemory, ProtectedFile
from arbitrage_live_v2.common import Rejected, canonical
from arbitrage_live_v2.engine import Engine
from arbitrage_live_v2.transport import VenueTransport
from conftest import NOW
from test_account_recovery import CREDS, pending


@pytest.fixture
def storage(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('account memory must not contact the network')
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    if sys.platform == 'win32':
        yield ProtectedFile(tmp_path, 'test')
        return
    if sys.platform != 'darwin':
        pytest.skip('OS integration test')
    from arbitrage_live_v2.mac_vault import Keychain
    password = os.urandom(32)
    ref = c.c_void_p()
    api = c.CDLL('/System/Library/Frameworks/Security.framework/Security')
    assert api.SecKeychainCreate(os.fsencode(tmp_path / 'fixture.keychain'), len(password), password,
                                 False, None, c.byref(ref)) == 0
    try:
        yield ProtectedFile(tmp_path, 'test', keychain=Keychain(os.urandom(8).hex().encode(), ref.value))
    finally:
        assert api.SecKeychainDelete(ref) == 0


def test_remember_restart_forget_without_account_io(env, storage):
    e = env.engine
    e.transport = VenueTransport(environ={})
    memory = e.account_memory = AccountMemory(e, storage)
    e.configure_credentials(CREDS)
    with pytest.raises(Rejected, match='核对余额'):
        memory.manage({'action': 'remember'})
    assert not storage.path.exists()
    e.transport.connected = True
    e.transport.prepare_account_read = lambda: None
    e.transport.wallet = env.transport.wallet
    e.transport.open_orders = lambda: []
    e.sync_wallet()
    assert memory.manage({'action': 'remember'})['current']
    for value in CREDS.values():
        for blob in (storage.path.read_bytes(), canonical(e.state()), canonical(env.store.events()),
                     canonical(env.store.read())):
            assert value.encode() not in blob
    new = Engine(env.store, env.core, env.feed, transport=VenueTransport(environ={}), clock=lambda: NOW)
    try:
        saved = new.account_memory = AccountMemory(new, storage)
        saved.restore()
        assert saved.current and new.transport.account_values() == CREDS
        assert not new.live_enabled and not new.transport.connected and not new.state()['wallet']['atUs']
        assert not saved.manage({'action': 'forget'})['saved']
        assert not storage.path.exists() and new.transport.account_values() == CREDS
        new.configure_credentials({'clear': True})
        assert not any(new.transport.credential_status().values())
    finally:
        new.close()


@pytest.mark.parametrize('cause', ['corrupt', 'environment', 'wrong_account', 'pending_same'])
def test_restore_fails_closed_and_keeps_pending_account(env, storage, cause):
    key, _, _, transport = pending(env)
    creds = CREDS.copy()
    if cause == 'wrong_account':
        private = '0x' + '2'*64
        creds.update(PRIVATE_KEY=private, WALLET=Account.from_key(private).address)
    storage.save(creds)
    if cause == 'corrupt':
        storage.path.write_bytes(storage.path.read_bytes()[:-1])
    if cause == 'environment':
        transport.configure_credentials(dict(API_KEY='environment-only'))
    before = storage.path.read_bytes()
    memory = env.engine.account_memory = AccountMemory(env.engine, storage)
    memory.restore()
    assert memory.current == (cause == 'pending_same')
    if cause != 'pending_same':
        assert not transport.credential_status()['PRIVATE_KEY']
        assert transport.credential_status()['API_KEY'] == (cause == 'environment')
    assert before == storage.path.read_bytes()
    assert env.store.read()['orders'][key]['status'] == 'UNKNOWN' and not env.engine.live_enabled
