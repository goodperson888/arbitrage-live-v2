"""Per-Windows-user device key, independent of wallet, network and installation folder."""

import ctypes
import hashlib
import json
import os
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from .entitlement import enc


class Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def protect(data, entropy, encrypt):
    api = ctypes.windll.crypt32
    fn = api.CryptProtectData if encrypt else api.CryptUnprotectData
    src, salt = ctypes.create_string_buffer(data), ctypes.create_string_buffer(entropy)
    result = Blob()
    if not fn(
        ctypes.byref(Blob(len(data), ctypes.addressof(src))),
        None,
        ctypes.byref(Blob(len(entropy), ctypes.addressof(salt))),
        None,
        None,
        1,
        ctypes.byref(result),
    ):
        raise OSError("无法读取本设备授权，请使用原 Windows 用户并保留原账本")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


class WindowsVault:
    def __init__(self, public):
        import winreg

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.restype = ctypes.c_void_p
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        # The OS closes this handle on process exit, including an unclean exit.
        self.handle = kernel.CreateMutexW(None, False, "Global\\ArbitrageLiveV2Customer")
        if not self.handle or ctypes.get_last_error() == 183:
            raise RuntimeError("本机客户版已运行或无法取得单实例锁")
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as key:
            machine = winreg.QueryValueEx(key, "MachineGuid")[0]
        self.entropy = hashlib.sha256((machine + public["licensePublic"]).encode()).digest()
        self.home = (
            Path(os.environ["LOCALAPPDATA"])
            / "ArbitrageLiveV2Customer"
            / hashlib.sha256(public["licensePublic"].encode()).hexdigest()[:16]
        )
        self.home.mkdir(parents=True, exist_ok=True)
        self.path = self.home / "device.dat"
        if self.path.exists():
            self.record = json.loads(protect(self.path.read_bytes(), self.entropy, False))
        else:
            self.record = dict(device=enc(X25519PrivateKey.generate().private_bytes_raw()))
            self.write(None, 0)

    def read(self):
        return self.record.copy()

    def write(self, code, high):
        record = dict(self.record, code=code, high=high)
        data = protect(json.dumps(record).encode(), self.entropy, True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, self.path)
        self.record = record
