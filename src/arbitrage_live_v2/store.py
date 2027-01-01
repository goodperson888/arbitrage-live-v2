from __future__ import annotations

import json
import os
import sqlite3
import threading
import zlib
from contextlib import contextmanager
from pathlib import Path

from .common import Rejected, canonical, digest, now_us
from .entry_audit import VIEWS

ENTITY_KINDS = ("bundles", "instances", "orders", "fills", "positions", "cycles")
OPEN_ORDERS = ("INTENT", "PREPARED", "SUBMITTING", "ACKNOWLEDGED", "PARTIAL", "UNKNOWN", "CANCEL_REQUESTED")


def initial_state():
    return dict(
        version=1,
        active=None,
        bundles={},
        instances={},
        orders={},
        fills={},
        positions={},
        cycles={},
        config=dict(
            allocation="100",
            maxOrder="10",
            maxExposure="25",
            maxDailyLoss="10",
            maxDrawdown="20",
            maxClockUs=500000,
            maxBookAgeUs=2000000,
            maxWalletAgeUs=15000000,
            baseAmount=None,
            capitalMode="auto",
            amountMode="total",
            amountPolicyVersion=2,
            riskVersion=2,
            maxDepthUsagePct="80",
            executionPolicyVersion=2,
            depthHeadroomEnabled=False,
            # Only inserted for a new ledger. Existing settings keep their saved or legacy policy.
            depthReview="entry",
            localBookRecheck=True,
            minOrderPolicy="venue",
            fokRetryEnabled=False,
            fokMaxRetries=2,
            fokRetryIntervalMs=1000,
            fokRetryWindowMs=5000,
        ),
        wallet=dict(balance=None, allowance=None, atUs=0, status="未连接"),
        daily={},
        peakEquity="0",
        pnl="0",
        halted=None,
        lastTickUs=0,
        market=None,
        probes={},
        trail=[],
        grid=None,
        observedMarket=None,
    )


class Store:
    """One writer per data directory; every state transition and event commits together."""

    def __init__(self, directory: Path):
        self.clock = now_us
        self.bundle_codec = None
        self.directory = Path(directory).resolve()
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._file = (self.directory / "writer.lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                self._file.seek(0)
                self._file.write(b"0")
                self._file.flush()
                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._file.close()
            raise Rejected("该数据目录已有 V2 进程，禁止重复运行") from None
        self.path = self.directory / "live-v2.sqlite3"
        self.db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
          CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS events (
            seq INTEGER PRIMARY KEY, at_us INTEGER NOT NULL, kind TEXT NOT NULL,
            body TEXT NOT NULL, previous_hash TEXT NOT NULL, hash TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS availability (
            minute INTEGER PRIMARY KEY, sampled INTEGER NOT NULL, books INTEGER NOT NULL,
            clock INTEGER NOT NULL, enabled INTEGER NOT NULL, ready INTEGER NOT NULL);
          CREATE TABLE IF NOT EXISTS observations (
            at_us INTEGER PRIMARY KEY, body TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS runtime_errors (
            minute INTEGER NOT NULL, fingerprint TEXT NOT NULL, body TEXT NOT NULL,
            first_us INTEGER NOT NULL, last_us INTEGER NOT NULL, n INTEGER NOT NULL,
            PRIMARY KEY(minute,fingerprint));
          CREATE INDEX IF NOT EXISTS runtime_error_first ON runtime_errors(first_us);
          CREATE INDEX IF NOT EXISTS runtime_error_last ON runtime_errors(last_us);
          CREATE TABLE IF NOT EXISTS entities (
            kind TEXT NOT NULL, id TEXT NOT NULL, body BLOB NOT NULL,
            status TEXT NOT NULL, at_us INTEGER NOT NULL, owner TEXT NOT NULL,
            PRIMARY KEY(kind,id));
          CREATE INDEX IF NOT EXISTS entity_status ON entities(kind,status,at_us);
          CREATE INDEX IF NOT EXISTS entity_owner ON entities(kind,owner);
          CREATE INDEX IF NOT EXISTS event_time ON events(at_us);
          CREATE INDEX IF NOT EXISTS event_kind_time ON events(kind,at_us);
          CREATE INDEX IF NOT EXISTS event_kind_seq ON events(kind,seq);
        """)
        self.db.execute("INSERT OR IGNORE INTO state VALUES(1, ?)", (canonical(initial_state()).decode(),))
        # A local schema transition is atomic; previous V2 snapshots are never reset.
        meta = self._decode(self.db.execute("SELECT body FROM state WHERE id=1").fetchone()[0])
        if any(kind in meta for kind in ENTITY_KINDS):
            self.db.execute("BEGIN IMMEDIATE")
            try:
                for kind in ENTITY_KINDS:
                    for key, value in meta.pop(kind, {}).items():
                        self._write_entity(kind, key, value)
                meta["entitySchema"] = 1
                self.db.execute("UPDATE state SET body=? WHERE id=1", (self._encode(meta),))
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        if meta.get("entitySchema") != 1:
            raise Rejected("未知V2账本结构，不能自动重置")
        statuses = (*OPEN_ORDERS, "FILLED", "PARTIAL_FILLED", "CANCELED", "REJECTED")
        placeholders = ",".join("?" for _ in statuses)
        if self.db.execute(
            f"SELECT 1 FROM entities WHERE kind='orders' AND status NOT IN ({placeholders}) LIMIT 1", statuses
        ).fetchone():
            raise Rejected("存在未知订单状态，禁止静默恢复")
        if os.name != "nt":
            os.chmod(self.path, 0o600)

    @staticmethod
    def _encode(value):
        return b"Z" + zlib.compress(canonical(value), 3)

    @staticmethod
    def _decode(body):
        return json.loads(zlib.decompress(body[1:]) if isinstance(body, bytes) and body[:1] == b"Z" else body)

    def _write_entity(self, kind, key, value):
        if kind == "bundles" and self.bundle_codec:
            value = self.bundle_codec.seal(value)
        at = value.get("updatedUs", value.get("createdUs", value.get("resolvedUs", 0)))
        owner = value.get("orderId", value.get("instanceId", ""))
        self.db.execute(
            "INSERT INTO entities(kind,id,body,status,at_us,owner) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(kind,id) DO UPDATE SET body=excluded.body,status=excluded.status,"
            "at_us=excluded.at_us,owner=excluded.owner",
            (kind, key, self._encode(value), value.get("status", ""), at, owner),
        )

    def maintenance_state(self, include_orders=False):
        """Scheduling hints only. Never load history or fills on the worker's idle path."""
        with self.lock:
            state = self._decode(self.db.execute('SELECT body FROM state WHERE id=1').fetchone()[0])
            active = state.get('active')
            state['instances'], state['orders'] = {}, {}
            if active:
                row = self.db.execute("SELECT body FROM entities WHERE kind='instances' AND id=?", (active,)).fetchone()
                if row:
                    state['instances'][active] = self._decode(row[0])
            if include_orders:
                marks = ','.join('?' for _ in OPEN_ORDERS)
                rows = self.db.execute(f"SELECT id,status FROM entities WHERE kind='orders' AND status IN ({marks})", OPEN_ORDERS)
                state['orders'] = {key: dict(id=key, status=status) for key, status in rows}
            return state

    def read(self, *, _original=None, _review_key=None):
        """Working set: all unresolved exposure plus recent history. Full history stays indexed."""
        def entity(kind, key, body):
            # Current compressed rows were encoded with canonical(). Keep the already
            # decompressed bytes for change detection. Legacy JSON may have whitespace.
            if isinstance(body, bytes) and body[:1] == b'Z':
                raw = zlib.decompress(body[1:])
                value = json.loads(raw)
            else:
                value = json.loads(body)
                raw = canonical(value) if _original is not None else None
            if kind == "bundles" and self.bundle_codec:
                value = self.bundle_codec.restore(value, key, self.bundle_core)
                raw = canonical(value) if _original is not None else None
            if _original is not None:
                _original[kind][key] = raw
            return value

        with self.lock:
            state = self._decode(self.db.execute("SELECT body FROM state WHERE id=1").fetchone()[0])
            for kind in ("bundles", "instances"):
                state[kind] = {
                    key: entity(kind, key, body)
                    for key, body in self.db.execute("SELECT id,body FROM entities WHERE kind=?", (kind,))
                }
            for kind, statuses in (("orders", OPEN_ORDERS), ("positions", ("OPEN",))):
                placeholders = ",".join("?" for _ in statuses)
                # Send reviews need ALL open exposure, not the last 100 closed trades.
                if _review_key is not None:
                    rows = self.db.execute(
                        f"SELECT id,body FROM entities WHERE kind=? AND (status IN ({placeholders}) OR id=?)",
                        (kind, *statuses, _review_key))
                else:
                    rows = self.db.execute(
                        f"SELECT id,body FROM entities WHERE kind=? AND (status IN ({placeholders}) OR id IN "
                        "(SELECT id FROM entities WHERE kind=? ORDER BY rowid DESC LIMIT 100)) ORDER BY rowid",
                        (kind, *statuses, kind))
                state[kind] = {key: entity(kind, key, body) for key, body in rows}
            state["cycles"] = {} if _review_key is not None else {key: entity('cycles', key, body) for key, body in self.db.execute(
                "SELECT id,body FROM entities WHERE kind='cycles' ORDER BY rowid DESC LIMIT 100")}
            # OPEN positions may belong to older terminal orders. Keep their order evidence.
            for position in state["positions"].values():
                if position["status"] == "OPEN" and position.get("orderId") and position["orderId"] not in state["orders"]:
                    row = self.db.execute("SELECT body FROM entities WHERE kind='orders' AND id=?",
                                          (position["orderId"],)).fetchone()
                    if row:
                        state["orders"][position["orderId"]] = entity('orders', position['orderId'], row[0])
            keys = list(state["orders"])
            state["fills"] = {}
            if _review_key is not None:
                predecessor = state['orders'].get(_review_key, {}).get('retryOf')
                if predecessor and predecessor not in state['orders']:
                    row = self.db.execute("SELECT body FROM entities WHERE kind='orders' AND id=?",
                                          (predecessor,)).fetchone()
                    if row:
                        state['orders'][predecessor] = entity('orders', predecessor, row[0])
                return state
            if keys:
                placeholders = ",".join("?" for _ in keys)
                state["fills"] = {
                    key: entity('fills', key, body)
                    for key, body in self.db.execute(
                        f"SELECT id,body FROM entities WHERE kind='fills' AND owner IN ({placeholders})", keys
                    )
                }
            return state

    def open_markets(self):
        """The public settlement worker needs no order or fill history."""
        with self.lock:
            markets = [self._decode(body)['market'] for body, in self.db.execute(
                "SELECT body FROM entities WHERE kind='positions' AND status='OPEN'")]
        return {market['marketId']: market for market in markets}

    @contextmanager
    def write_batch(self):
        """Serialized durable writes, including feed-only events without a ledger read."""
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                yield
                self.db.execute('COMMIT')
            except BaseException:
                self.db.execute('ROLLBACK')
                raise

    def save_features(self, saved):
        with self.write_batch():
            meta = self._decode(self.db.execute('SELECT body FROM state WHERE id=1').fetchone()[0])
            meta['features'] = saved
            self.db.execute('UPDATE state SET body=? WHERE id=1', (self._encode(meta),))

    @contextmanager
    def transaction(self, *, review_key=None):
        with self.write_batch():
            previous = {kind: {} for kind in ENTITY_KINDS}
            state = self.read(_original=previous, _review_key=review_key)
            yield state
            for kind in ENTITY_KINDS:
                for key, value in state[kind].items():
                    if previous[kind].get(key) != canonical(value):
                        self._write_entity(kind, key, value)
            metadata = {k: v for k, v in state.items() if k not in ENTITY_KINDS}
            self.db.execute('UPDATE state SET body=? WHERE id=1', (self._encode(metadata),))

    def history(self, kind, cursor=None, limit=100):
        if kind not in {"orders", "positions", "fills", "instances", "cycles"}:
            raise Rejected("未知历史记录类型")
        with self.lock:
            rows = self.db.execute(
                "SELECT rowid,body FROM entities WHERE kind=? AND rowid < ? ORDER BY rowid DESC LIMIT ?",
                (kind, cursor if cursor is not None else 9223372036854775807, min(100, max(1, limit))),
            ).fetchall()
            return dict(
                items=[self._decode(body) for _, body in rows], nextCursor=rows[-1][0] if rows else None
            )

    def event(self, kind, *, at_us=None, **details):
        # Called inside a state transaction so a crash cannot separate money and evidence.
        row = self.db.execute("SELECT seq, hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
        seq, previous = (row[0] + 1, row[1]) if row else (1, "0" * 64)
        at = self.clock() if at_us is None else at_us
        body = canonical(details).decode()
        hashed = digest(dict(seq=seq, atUs=at, type=kind, details=details, previousHash=previous))
        self.db.execute("INSERT INTO events VALUES(?,?,?,?,?,?)", (seq, at, kind, body, previous, hashed))

    def events(self, limit=100, *, important=False, before_seq=None, view=None):
        if type(limit) is not int or not 1 <= limit <= 500:
            raise Rejected("limit必须为1至500的整数")
        if before_seq is not None and (type(before_seq) is not int or not 0 <= before_seq <= 9223372036854775807):
            raise Rejected("beforeSeq必须是非负整数")
        if view not in (None, 'all', 'important', *VIEWS):
            raise Rejected("未知事件分类")
        with self.lock:
            conditions, params = ["seq < ?"], [before_seq if before_seq is not None else 9223372036854775807]
            if important or view == 'important':
                conditions.append("kind NOT IN ('WALLET_RECONCILED','WALLET_SAMPLE_SUPERSEDED','PROBE_SEEN','OBSERVED_INTENT')")
            if view in VIEWS:
                kinds = VIEWS[view]
                conditions.append("kind IN (" + ','.join('?' for _ in kinds) + ")")
                params.extend(kinds)
            rows = self.db.execute(
                "SELECT seq,at_us,kind,body,hash FROM events WHERE " + " AND ".join(conditions) + " ORDER BY seq DESC LIMIT ?",
                (*params, min(500, max(1, limit))),
            ).fetchall()
        return [dict(seq=r[0], atUs=r[1], type=r[2], details=json.loads(r[3]), hash=r[4]) for r in rows]

    def control_events(self, kinds, limit=100):
        placeholders = ",".join("?" for _ in kinds)
        with self.lock:
            rows = self.db.execute(
                f"SELECT seq,at_us,kind,body FROM events WHERE kind IN ({placeholders}) ORDER BY seq DESC LIMIT ?",
                (*kinds, min(100, max(1, limit))),
            ).fetchall()
        return [dict(seq=r[0], atUs=r[1], type=r[2], details=json.loads(r[3])) for r in rows]

    def events_after(self, after_seq=0, limit=100):
        """Forward-only, bounded read API; transition evidence is never pruned."""
        if type(after_seq) is not int or not 0 <= after_seq <= 9223372036854775807:
            raise Rejected("afterSeq必须是非负整数")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise Rejected("limit必须为1至500的整数")
        with self.lock:
            latest = self.db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
            rows = self.db.execute(
                "SELECT seq,at_us,kind,body,previous_hash,hash FROM events "
                "WHERE seq > ? ORDER BY seq LIMIT ?", (after_seq, limit + 1),
            ).fetchall()
        items = [dict(seq=r[0], atUs=r[1], type=r[2], details=json.loads(r[3]),
                      previousHash=r[4], hash=r[5]) for r in rows[:limit]]
        return dict(schemaVersion=1, items=items,
                    nextAfterSeq=items[-1]["seq"] if items else after_seq,
                    hasMore=len(rows) > limit, latestSeq=latest)

    def observe(self, at, snapshot):
        # Bounded audit samples; full opportunity evidence belongs to transition events.
        snapshot = dict(snapshot, books={
            side: dict(book, asks=book["asks"][:20], totalAskLevels=len(book["asks"]))
            for side, book in snapshot.get("books", {}).items()
        })
        body = zlib.compress(canonical(snapshot), level=3)
        self.db.execute("INSERT OR IGNORE INTO observations VALUES(?,?)", (at, body))
        # Compressed one-second snapshots for 24h; money and transition events are never pruned.
        self.db.execute("DELETE FROM observations WHERE at_us < ?", (at - 24 * 3600 * 1000000,))

    def verify_events(self):
        previous = "0" * 64
        with self.lock:
            for seq, at, kind, body, prev, hashed in self.db.execute("SELECT * FROM events ORDER BY seq"):
                if prev != previous or hashed != digest(
                    dict(seq=seq, atUs=at, type=kind, details=json.loads(body), previousHash=prev)
                ):
                    raise Rejected("审计链损坏，禁止恢复交易")
                previous = hashed

    def close(self):
        with self.lock:
            self.db.close()
            self._file.close()
