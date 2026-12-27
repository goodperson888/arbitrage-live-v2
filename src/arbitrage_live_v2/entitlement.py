"""Offline customer grants. No service lookup, wallet key or proxy dependency."""

import base64
import hashlib
import json
import os
import struct
import time
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .common import Rejected, strict_json

DEVICE = b"AV2D1."
GRANT = b"AV2L1."
PACKAGE = b"AV2E1."
DAY = 86400
ADMIN_HOME = Path.home() / ".arbitrage-v2-issuer"


def enc(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def dec(text, size=None):
    raw = base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    if enc(raw) != text or (size is not None and len(raw) != size):
        raise ValueError("编码不正确")
    return raw


def wrapping_key(shared, header):
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=GRANT + header).derive(shared)


def device_code(pub):
    return DEVICE.decode() + enc(pub + hashlib.sha256(DEVICE + pub).digest()[:4])


def parse_public(text):
    obj = json.loads(text)
    if set(obj) != {"format", "licensePublic", "strategyPublic"} or obj["format"] != "AV2Public1":
        raise ValueError("只允许构建用公钥")
    if dec(obj["licensePublic"], 32) == dec(obj["strategyPublic"], 32):
        raise ValueError("签名公钥必须独立")
    return obj


def decrypt_package(text, public, key):
    try:
        if not text.startswith(PACKAGE.decode()) or len(text) > 350000:
            raise ValueError
        data = dec(text[len(PACKAGE) :])
        body, signature = data[:-64], data[-64:]
        Ed25519PublicKey.from_public_bytes(dec(public["strategyPublic"], 32)).verify(
            signature, PACKAGE + body
        )
        return AESGCM(key).decrypt(body[:12], body[12:], PACKAGE)
    except Exception:
        raise Rejected("加密策略签名或内容校验失败，请确认签发来源和文件完整性") from None


def internal_package(text):
    try:
        home = Path(os.environ.get("ARB_V2_ISSUER_HOME", ADMIN_HOME))
        public = parse_public((home / "customer-public.json").read_text("utf8"))
        paper = json.loads((home / "paper-issuer.json").read_text("utf8"))
        key = dec(paper["encryptionKey"], 32)
    except Exception:
        raise Rejected("内部版读取加密包需要本机签发器配置") from None
    return decrypt_package(text, public, key)


def summary(bundle):
    view = {k: bundle[k] for k in ("runtime", "contentHash", "definitionHash", "sizing", "provenance")}
    sid = bundle["strategy"]["id"]
    view.update(
        strategy=dict(
            id=sid, name=sid, definitionVersion=bundle["strategy"].get("definitionVersion", "已验证")
        ),
        protected=True,
        continuousBooks=bool(bundle["strategy"]["definition"].get("gapReset")),
    )
    return view


class License:
    def __init__(self, public, vault, clock=time.time):
        self.public, self.vault, self.clock = public, vault, clock
        record = vault.read()
        self.device = X25519PrivateKey.from_private_bytes(dec(record["device"], 32))
        self.pub = self.device.public_key().public_bytes_raw()
        self.until = self.key = None
        self.high = record.get("high", 0)
        self.cache = {}
        self.saved = self.high
        if record.get("code"):
            self.until, self.key = self.unpack(record["code"])
        self.code = record.get("code")

    def unpack(self, text):
        try:
            if not text.startswith(GRANT.decode()) or len(text) > 400:
                raise ValueError
            data = dec(text[len(GRANT) :], 16 + 8 + 32 + 12 + 48 + 64)
            head, nonce, body, signature = data[:56], data[56:68], data[68:-64], data[-64:]
            Ed25519PublicKey.from_public_bytes(dec(self.public["licensePublic"], 32)).verify(
                signature, GRANT + data[:-64]
            )
            if head[:16] != hashlib.sha256(self.pub).digest()[:16]:
                raise Rejected("此激活码属于另一台设备")
            shared = self.device.exchange(X25519PublicKey.from_public_bytes(head[24:]))
            key = AESGCM(wrapping_key(shared, head)).decrypt(nonce, body, GRANT + head)
            return struct.unpack(">Q", head[16:24])[0], key
        except Rejected:
            raise
        except Exception:
            raise Rejected("激活码无效或签发方不匹配") from None

    def timestamp(self, now):
        self.high = max(self.high, int(self.clock()), now // 1000000)
        return self.high

    def checkpoint(self, now):
        previous = self.saved
        t = self.timestamp(now)
        if t - previous >= 300 or (self.until and previous < self.until <= t):
            self.vault.write(self.code, t)
            self.saved = t

    def install(self, text, now):
        if not isinstance(text, str):
            raise Rejected("请粘贴激活码")
        text = "".join(text.split())
        until, key = self.unpack(text)
        t = self.timestamp(now)
        if until and (until <= t or self.until == 0 or (self.until and until < self.until)):
            raise Rejected("不能使用过期或缩短现有期限的激活码")
        if self.key and self.key != key:
            raise Rejected("授权密钥不兼容原有策略，请联系签发方")
        self.vault.write(text, t)
        self.saved, self.code, self.until, self.key = t, text, until, key

    def valid(self, now):
        return self.until is not None and (not self.until or self.timestamp(now) < self.until)

    def require(self, now):
        if not self.valid(now):
            raise Rejected("需要有效授权，不能新开轮次、试单、切换策略或修改资金配置")

    def unpack_bundle(self, text, core):
        bundle = core.validate(decrypt_package(text, self.public, self.key))
        self.cache[text] = bundle
        return self.cache[text]

    def restore(self, row, key, core):
        text = row.get("encrypted")
        if text and text not in self.cache:
            # Keep signed prior versions readable for reconciliation. Engine startup
            # revalidates every restored bundle and halts new orders on incompatibility.
            self.cache[text] = strict_json(decrypt_package(text, self.public, self.key))
        if not text or self.cache[text]["contentHash"] != key:
            raise Rejected("客户账本只允许原始加密策略")
        return self.cache[text]

    def seal(self, bundle):
        for text, original in self.cache.items():
            if original == bundle:
                return dict(summary(bundle), encrypted=text)
        raise Rejected("策略未通过签名校验")

    def finishing(self, state, inst):
        if not inst or not self.key or not state.get("finishConsentV1"):
            return False
        a = inst["account"]
        bound = state.get("licensedCycle") or {}
        return bool(
            bound.get("instance") == inst["id"]
            and state["active"] == inst["id"]
            and bound.get("cycle") == a["cycleId"]
            and bound.get("config") == inst["configHash"]
            and bound.get("bundle") == inst["contentHash"]
            and not a["failureStopped"]
            and state["bundles"][inst["contentHash"]]["sizing"]["mode"] == "martin11"
            and (a["cycleTrades"] or a["position"])
            and a["step"] < 11
        )

    def bind(self, state, inst, order, now):
        if self.valid(now) and not order.get("manualTest"):
            state["licensedCycle"] = dict(
                instance=inst["id"],
                cycle=order["cycleId"],
                bundle=inst["contentHash"],
                config=inst["configHash"],
                owner=state.get("accountIdentity"),
            )

    def awaiting_first_fill(self, state, inst):
        if not inst:
            return False
        bound = state.get("licensedCycle") or {}
        pending = inst["account"].get("pending") or {}
        order = state["orders"].get(pending.get("orderId")) or {}
        return bool(
            bound.get("instance") == inst["id"]
            and bound.get("cycle") == inst["account"]["cycleId"]
            and order.get("cycleId") == bound["cycle"]
            and not order.get("manualTest")
            and order.get("status") in ("SUBMITTING", "ACKNOWLEDGED", "PARTIAL")
            and inst["account"]["sizing"] == "martin11"
        )

    def allowed(self, state, inst, now, manual=False):
        if self.valid(now):
            return True
        bound = state.get("licensedCycle") or {}
        return (
            not manual and self.finishing(state, inst) and bound.get("owner") == state.get("accountIdentity")
        )

    def view(self, state, inst, now):
        valid = self.valid(now)
        days = max(0, (self.until - self.timestamp(now) + DAY - 1) // DAY) if self.until else None
        finishing = not valid and self.finishing(state, inst)
        return dict(
            customer=True,
            device=device_code(self.pub),
            active=valid,
            finishing=finishing,
            expires=self.until,
            days=days,
            consent=bool(state.get("finishConsentV1")),
            reminder=next((x for x in (1, 3, 7) if days and days <= x), None),
        )
