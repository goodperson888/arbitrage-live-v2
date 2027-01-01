"""Explicit, bounded client export. Read a consistent SQLite snapshot off the trading path."""

from contextlib import closing
import json
import os
import secrets
import sqlite3
import threading
import time
import zlib

from . import __version__, follow_evidence
from .audit_history import _window
from .common import Rejected, canonical
from .comparison_projection import CONTROL, KINDS, LOCAL, Projection, bundle, enums, hashes, numbers, obj

LIMIT = 16 * 1024**2
TOO_BIG = "客户对照包超出大小、耗时或记录上限，请缩短查询时段后重试"
_EXPORT = threading.Lock()


def _seed(directory):
    # Local random source identity, unrelated to a wallet, computer name, or network address.
    path = directory / ".comparison-source"
    if path.is_symlink():
        raise Rejected("对照来源文件不能为符号链接")
    if not path.exists():
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            stream.write(secrets.token_bytes(32))
            stream.flush()
            os.fsync(stream.fileno())
    with path.open("rb") as stream:
        seed = stream.read(33)
    if len(seed) != 32:
        raise Rejected("本机对照来源标识损坏，请恢复原文件")
    return seed


class Snapshot:
    def __init__(self, db, seed, start, end, now):
        self.db = db
        self.proj = Projection(seed)
        self.start, self.end = start, end
        self.deadline = time.monotonic() + 15
        self.remaining = 192 * 1024**2
        self.size = 0
        self.instances, self.centers, self.orders = set(), set(), {}
        self.updates = {}
        self.data = dict(
            application="arbitrage-live-v2",
            reportType="clientComparison",
            schemaVersion=1,
            version=__version__,
            comparisonPolicy=dict(
                version=2,
                allowDifferentRuntimeConfig=True,
                strictDimensions=[
                    "strategyBundle", "market", "mode", "sizing", "amountMode", "feePolicy"
                ],
                evidence=dict(
                    mode="candidate_window",
                    windowBeforeUs=3_000_000,
                    windowAfterUs=3_000_001,
                    fullSecondBySecondSnapshots=False,
                    networkRequestsAdded=False,
                ),
            ),
            deviceId=self.proj.alias("device", "source"),
            exportedAtUs=now,
            startUs=start,
            endUs=end,
            bundles={},
            instances={},
            orders={},
            fills={},
            positions={},
            events=[],
            observations=[],
        )

    def decode(self, raw, *, sample=False):
        if time.monotonic() > self.deadline or len(raw) > 2 * 1024**2:
            raise Rejected(TOO_BIG)
        if sample or isinstance(raw, bytes) and raw[:1] == b"Z":
            decoder = zlib.decompressobj()
            raw = decoder.decompress(raw if sample else raw[1:], 2 * 1024**2)
            if not decoder.eof:
                raise Rejected(TOO_BIG)
        self.remaining -= len(raw)
        if self.remaining < 0:
            raise Rejected(TOO_BIG)
        return json.loads(raw)

    def add(self, kind, row):
        self.size += len(canonical(row))
        if self.size > LIMIT or len(self.data[kind]) >= 50000:
            raise Rejected(TOO_BIG)
        self.data[kind].append(row)

    def entity(self, kind, key):
        row = self.db.execute("SELECT body FROM entities WHERE kind=? AND id=?", (kind, key)).fetchone()
        if not row:
            raise Rejected("缺少原始策略实例或策略包，无法核实归属")
        return self.decode(row[0])

    def profile(self, iid):
        raw = self.entity("instances", iid)
        key = raw["contentHash"]
        if key not in self.data["bundles"]:
            safe = bundle(self.entity("bundles", key))
            if safe.get("contentHash") != key:
                raise Rejected("历史策略包指纹不一致")
            self.data["bundles"][key] = safe
        b = self.data["bundles"][key]
        cfg = obj(raw.get("config"))
        alias = self.proj.alias("instanceId", iid)
        self.data["instances"][alias] = dict(
            id=alias,
            contentHash=key,
            strategyId=b["strategy"]["id"],
            sizing=b["sizing"]["mode"],
            **numbers(raw, "createdUs"),
            **hashes(raw, "configHash"),
            **enums(raw, status=("active", "archived")),
            **numbers(cfg, "baseAmount"),
            **enums(cfg, amountMode=("principal", "total")),
        )

    def load_orders(self):
        # updatedUs can be days after decisionUs. Never use the end of the range as an update cutoff.
        rows = self.db.execute(
            "SELECT id,body FROM entities WHERE kind='orders' AND (at_us>=? OR at_us=0)", (self.start,)
        )
        for oid, body in rows:
            raw = self.decode(body)
            if raw.get("manualTest"):
                continue
            ev = obj(raw.get("comparisonEvidence"))
            at = ev.get("decisionUs") or raw.get("decisionUs") or raw["market"]["startUs"]
            if not self.start <= at < self.end:
                continue
            iid = raw["instanceId"]
            self.instances.add(iid)
            self.orders[oid] = iid
            self.centers.add(at)
            alias = self.proj.alias("orderId", oid)
            self.updates[alias] = raw.get('updatedUs')
            item = dict(self.proj.trade(raw), id=alias)
            self.data["orders"][alias] = item
            self.size += len(canonical(item))
            if self.size > LIMIT:
                raise Rejected(TOO_BIG)
            for kind, fields in [
                ("fills", "quantity price principal fee"),
                ("positions", "quantity cost fee pnl"),
            ]:
                for key, data in self.db.execute(
                    "SELECT id,body FROM entities WHERE kind=? AND owner=?", (kind, oid)
                ):
                    child = self.decode(data)
                    if child.get("instanceId", iid) != iid or child["orderId"] != oid:
                        raise Rejected("订单关联关系不一致，已停止导出")
                    cid = self.proj.alias(kind, key)
                    self.data[kind][cid] = dict(
                        id=cid,
                        orderId=alias,
                        instanceId=item["instanceId"],
                        **enums(child, status=("OPEN", "RESOLVED", "CONFIRMED")),
                        **numbers(child, fields),
                    )
                    if kind == 'positions':
                        self.data[kind][cid].update(follow_evidence.settlement(child, item['market']))
                    if len(self.data[kind]) > 20000:
                        raise Rejected(TOO_BIG)

    def events(self):
        previous = []
        for kind in CONTROL:
            row = self.db.execute(
                "SELECT at_us,seq,kind,body FROM events WHERE kind=? AND at_us<? "
                "ORDER BY at_us DESC,seq DESC LIMIT 1",
                (kind, self.start),
            ).fetchone()
            if row:
                previous.append(row)
        if previous:
            yield max(previous)
        marks = ",".join("?" for _ in KINDS)
        yield from self.db.execute(
            f"SELECT at_us,seq,kind,body FROM events INDEXED BY event_time "
            f"WHERE at_us>=? AND at_us<? AND kind IN ({marks}) ORDER BY at_us,seq",
            (self.start, self.end, *KINDS),
        )

    def load_events(self):
        for at, seq, kind, body in self.events():
            raw = self.decode(body)
            if raw.get("manualTest") or (kind in LOCAL and raw.get("orderId") not in self.orders):
                continue
            if kind in LOCAL:
                raw["instanceId"] = self.orders[raw["orderId"]]
            iid = raw.get("instanceId")
            if kind not in CONTROL and not iid:
                continue
            details = self.proj.event(kind, at, raw)
            if details is None:
                continue
            if iid and (at >= self.start or kind == "LIVE_ENABLED"):
                self.instances.add(iid)
            if kind in ("ATTEMPT", "RISK_REJECTED", *LOCAL):
                self.centers.add(at)
            self.add("events", dict(atUs=at, seq=seq, type=kind, details=details))

    def samples(self):
        # Merge overlapping windows, so retries never duplicate a sample or scan the entire day.
        last = self.start
        for at in sorted(self.centers):
            start, end = max(last, at - 3000000), min(self.end, at + 3000001)
            last = end
            for stamp, body in self.db.execute(
                "SELECT at_us,body FROM observations WHERE at_us>=? AND at_us<? ORDER BY at_us", (start, end)
            ):
                raw = obj(self.decode(body, sample=True).get("decisionTrace"))
                iid = raw.get("instanceId")
                if trace := self.proj.trace(raw, stamp, iid):
                    self.instances.add(iid)
                    self.add("observations", dict(atUs=stamp, decisionTrace=trace))

    def build(self):
        self.load_orders()
        self.load_events()
        self.samples()
        if not self.instances:
            raise Rejected("该时段没有可核实策略身份的记录，请更换时段；旧记录可用时段脱敏报告回放")
        if len(self.instances) > 256:
            raise Rejected(TOO_BIG)
        for iid in sorted(self.instances):
            self.profile(iid)
        if sum(len(self.data[k]) for k in ("instances", "bundles", "orders", "fills", "positions")) > 20000:
            raise Rejected(TOO_BIG)
        follow_evidence.annotate(self.data, self.updates)
        if len(canonical(self.data)) > LIMIT or time.monotonic() > self.deadline:
            raise Rejected(TOO_BIG)
        return self.data


def report(store, data):
    start, end, _ = _window(data)
    if not _EXPORT.acquire(blocking=False):
        raise Rejected("已有客户对照包正在生成，请稍后重试")
    try:
        seed = _seed(store.directory)
        with closing(sqlite3.connect(store.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            db.execute("SELECT seq FROM events LIMIT 1").fetchone()
            now = store.clock()
            if start > now:
                raise Rejected("查询起点晚于当前时间，请核对北京时间")
            return Snapshot(db, seed, start, min(end, now + 1), now).build()
    except Rejected:
        raise
    except (OSError, sqlite3.Error, zlib.error, KeyError, TypeError, ValueError, AttributeError):
        raise Rejected("无法完整读取对照数据，请检查数据目录权限、历史记录和查询范围") from None
    finally:
        _EXPORT.release()
