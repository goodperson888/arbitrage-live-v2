"""Opt-in, per-user account storage. Never serialize secrets to engine state or events."""

import os
from pathlib import Path
import sys
import tempfile

from .common import Rejected, canonical, strict_json
from .credential_bootstrap import FIELDS, validate_values


def complete(values):
    clean = validate_values(values)
    if set(clean) != set(FIELDS):
        raise Rejected('请先配置完整账户并核对余额')
    return clean


class ProtectedFile:
    def __init__(self, directory, scope, *, keychain=None):
        self.path = Path(directory) / 'account-v1.protected'
        self.context = b'AV2/account/1:' + scope.encode('ascii')
        self.keychain = keychain

    def _transform(self, raw, encrypt):
        if sys.platform == 'win32' and self.keychain is None:
            from .device_vault import protect
            return protect(raw, self.context, encrypt)
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from .mac_vault import Keychain, machine_id
        storage = self.keychain or Keychain(self.context)
        cipher = AESGCM(storage.get(encrypt and not self.path.exists()))
        aad = self.context + b':' + machine_id()
        if encrypt:
            nonce = os.urandom(12)
            return nonce + cipher.encrypt(nonce, raw, aad)
        return cipher.decrypt(raw[:12], raw[12:], aad)

    def load(self):
        if self.path.is_symlink() or not self.path.is_file() or self.path.stat().st_size > 65536:
            raise ValueError('invalid account file')
        return complete(strict_json(self._transform(self.path.read_bytes(), False)))

    def save(self, values):
        if self.path.is_symlink():
            raise ValueError('invalid account path')
        raw = canonical(complete(values))
        sealed = self._transform(raw, True)
        if self._transform(sealed, False) != raw:
            raise ValueError('account encryption check failed')
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as tmp:
            path = Path(tmp.name)
            try:
                tmp.write(sealed)
                tmp.flush()
                os.fsync(tmp.fileno())
                tmp.close()
                os.replace(path, self.path)
            finally:
                path.unlink(missing_ok=True)


class AccountMemory:
    def __init__(self, engine, storage):
        self.engine = engine
        self.storage = storage
        self.saved = storage.path.exists() or storage.path.is_symlink()
        self.current = False
        self.message = ''

    def status(self):
        return dict(available=True, saved=self.saved, current=self.current, message=self.message)

    def restore(self):
        """Called once before starting workers. Environment values always win as a unit."""
        engine = self.engine
        if not self.saved:
            return
        if any(engine.transport.credential_status().values()):
            self.message = '已设置环境变量，本次未加载记住的账户。'
            return
        try:
            values = self.storage.load()
            with engine.lock, engine.store.transaction() as state:
                identity = engine._identity(values)
                if not identity or state.get('accountIdentity') not in (None, identity.owner):
                    raise ValueError('account mismatch')
                engine._credential_guard(state, identity=identity)
                engine.transport.configure_credentials(values)
                engine._credentials_changed(state, 'ACCOUNT_MEMORY_RESTORED', identity)
            self.current = True
            self.message = '本机账户已恢复，请只读核对余额。自动交易未开启。'
            engine.account_setup.status = dict(status='idle', message='')
        except Exception:
            engine.transport.clear_credentials()
            self.message = '未能恢复本机账户。请检查系统用户、钥匙串权限和原账户；可手工恢复。原加密文件已保留。'

    def changed(self):
        self.current = False
        self.message = '本次凭据已更改，原加密副本未更新。请核对后重新记住或删除。' if self.saved else ''

    def manage(self, data):
        engine = self.engine
        if data not in ({'action': 'remember'}, {'action': 'forget'}):
            raise Rejected('本机账户操作无效')
        with engine.lock:
            if engine.live_enabled or engine.account_setup.status['status'] == 'running':
                raise Rejected('请先暂停实盘并等待账户设置完成')
            if data['action'] == 'forget':
                try:
                    self.storage.path.unlink(missing_ok=True)
                except OSError:
                    raise Rejected('无法删除本机加密副本，请检查文件权限') from None
                self.saved = self.current = False
                self.message = '已删除本机加密副本，本次进程凭据仍可用。'
                event = 'ACCOUNT_MEMORY_DELETED'
            else:
                state = engine.store.read()
                identity = engine._identity()
                engine._credential_guard(state, identity=identity)
                if (not identity or state.get('accountIdentity') != identity.owner
                        or not engine.transport.connected or not state['wallet'].get('atUs')):
                    raise Rejected('请先完成账户连接并只读核对余额')
                try:
                    self.storage.save(engine.transport.account_values())
                except Exception:
                    raise Rejected('无法加密保存，请检查系统用户、钥匙串和文件权限。未写入明文。') from None
                self.saved = self.current = True
                self.message = '已加密保存。下次联网启动时恢复，仍需核对余额并手动开启实盘。'
                event = 'ACCOUNT_MEMORY_SAVED'
            with engine.store.transaction():
                engine.store.event(event)
            return self.status()
