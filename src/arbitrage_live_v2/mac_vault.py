"""macOS customer identity. The wrapping secret never crosses a command line."""

import ctypes as c
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import subprocess
import tempfile

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .entitlement import enc


class Keychain:
    """Use the current user's login keychain. No synchronizable/iCloud items."""

    def __init__(self, account, keychain=None):
        self.api = c.CDLL("/System/Library/Frameworks/Security.framework/Security")
        service = b"com.arbitrage.livev2.customer"
        self.args = (c.c_void_p(keychain), len(service), service, len(account), account)

    def get(self, create):
        length, data = c.c_uint32(), c.c_void_p()
        rc = self.api.SecKeychainFindGenericPassword(*self.args, c.byref(length), c.byref(data), None)
        if rc == -25300 and create:  # errSecItemNotFound; locked or denied must never rotate a key.
            secret = os.urandom(32)
            if self.api.SecKeychainAddGenericPassword(*self.args, len(secret), secret, None) == 0:
                return secret
        if rc != 0:
            raise RuntimeError("无法访问原钥匙串项目。请使用原 macOS 用户并解锁登录钥匙串。")
        try:
            if length.value != 32:
                raise ValueError("钥匙串记录异常")
            return c.string_at(data, length.value)
        finally:
            self.api.SecKeychainItemFreeContent(None, data)


def machine_id():
    info = subprocess.check_output(
        ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice", "-a"], timeout=5
    )
    uuid = plistlib.loads(info)[0]["IOPlatformUUID"]
    if not isinstance(uuid, str) or len(uuid) != 36:
        raise ValueError("无法确认本机身份")
    return uuid.encode("ascii")


class MacVault:
    def __init__(self, public, *, directory=None, keychain=None):
        base = directory or Path.home() / "Library/Application Support/ArbitrageLiveV2Customer"
        issuer = hashlib.sha256(public["licensePublic"].encode("ascii")).hexdigest()[:16]
        self.home = base / issuer
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = (base / "customer.lock").open("a+b")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lock.close()
            raise RuntimeError("客户版已运行，请切换至原窗口。") from None
        self.path = self.home / "device.dat"
        try:
            self.aad = b"AV2/mac/1:" + issuer.encode() + b":" + machine_id()
            exists = self.path.exists()
            if not exists and (self.home / "ledger").exists():
                raise ValueError("Missing original device")
            storage = keychain or Keychain(issuer.encode())
            self.cipher = AESGCM(storage.get(not exists))
            if exists:
                raw = self.path.read_bytes()
                self.record = json.loads(self.cipher.decrypt(raw[:12], raw[12:], self.aad))
            else:
                self.record = dict(device=enc(X25519PrivateKey.generate().private_bytes_raw()))
                self.write(None, 0)
        except Exception:
            self.lock.close()
            raise RuntimeError(
                "无法读取设备授权，请使用原 Mac 用户、允许访问登录钥匙串并保留原账本。"
            ) from None

    def read(self):
        return self.record.copy()

    def write(self, code, high):
        record = dict(self.record, code=code, high=high)
        nonce = os.urandom(12)
        data = nonce + self.cipher.encrypt(nonce, json.dumps(record).encode(), self.aad)
        with tempfile.NamedTemporaryFile(dir=self.home, delete=False) as tmp:
            try:
                tmp.write(data)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp.name, self.path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        self.record = record
