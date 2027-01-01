"""Bounded background writer and forward sampler, isolated from account ledgers."""
from collections import deque
import json
import math
import os
from pathlib import Path
import queue
import threading
import time

from . import storage
from .contract import HORIZONS, SAMPLE_TOLERANCE_US, compact_book, markout, midpoint

FIELDS = {
    'eventId', 'kind', 'mode', 'source', 'accountId', 'strategyId', 'definitionHash',
    'marketId', 'side', 'sizing', 'step', 'budget', 'firstUs', 'endUs', 'atUs',
    'decisionUs', 'orderId', 'attemptId', 'referenceAsk', 'referenceMid', 'reason',
    'cap', 'quantity', 'cost', 'fee', 'vwap', 'anchorUs', 'timeBasis', 'clockSynced', 'clockGeneration',
    'submittedUs', 'acknowledgedUs', 'confirmedUs', 'exchangeExecutionUs',
    'plannedDelayMs', 'actualDelayMs', 'shadowStatus', 'shadowVwap', 'shadowQuantity',
    'shadowCost', 'shadowFee', 'shadowBasis', 'integrityIssue', 'attemptNo',
    'checkRejected', 'move1', 'move3', 'move5', 'venueRate', 'venueExponent', 'venueFeeEstimate',
    'resizeRejected', 'executionShallow',
    # Optional v0.3.6 comparison evidence. These are bounded JSON fields;
    # absence remains a valid legacy state and never gets backfilled.
    'contentHash', 'sourceHash', 'configHash', 'amountMode', 'initialCapital',
    'comparisonContext', 'reasonEvidence', 'decisionTrace', 'bookSummary',
    'riskReasons', 'wouldSend', 'blockReason',
}
NESTED_FIELDS = {'comparisonContext', 'reasonEvidence', 'decisionTrace', 'bookSummary', 'riskReasons'}


def _bounded(value, depth=0):
    """Keep optional evidence small and JSON-shaped before it enters the queue."""
    if depth > 4:
        return None
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:1024]
    if isinstance(value, list):
        return [_bounded(item, depth + 1) for item in value[:64]]
    if isinstance(value, dict):
        return {str(key)[:80]: _bounded(item, depth + 1) for key, item in list(value.items())[:64]}
    return None


class ExecutionTelemetry:
    def __init__(self, directory, *, capacity=4096, start=True):
        self.directory = Path(directory)
        self.path = self.directory / 'diagnostics.sqlite3'
        self.messages = queue.Queue(maxsize=capacity)
        self.closed = False
        self.health = dict(enabled=True, status='starting', dropped=0, errors=0,
                           invalid=0, outOfOrderSnapshots=0, processed=0, error=None)
        self.thread = None
        self._last_frame_us = 0
        self._labels = {}
        self._snapshot_lock = threading.Lock()
        self._frame_slots = threading.BoundedSemaphore(64)
        if start:
            self.thread = threading.Thread(target=self._run, name='execution-diagnostics', daemon=True)
            self.thread.start()

    def _put(self, kind, value):
        if self.closed or self.health['status'] == 'error':
            return False
        try:
            self.messages.put_nowait((kind, value))
            return True
        except queue.Full:
            self.health['dropped'] += 1
            return False

    def record(self, value):
        try:
            row = {k: (_bounded(v) if k in NESTED_FIELDS else v) for k, v in value.items() if k in FIELDS and (
                k in NESTED_FIELDS or v is None or isinstance(v, (bool, int, float)) or
                isinstance(v, str) and len(v) <= 1024)}
            if any(isinstance(v, float) and not math.isfinite(v) for v in row.values()):
                raise ValueError('nonfinite evidence')
            if (row.get('mode') not in ('paper', 'live', 'observe') or row.get('side') not in ('UP', 'DOWN')
                    or not all(row.get(k) for k in ('kind', 'source', 'accountId', 'strategyId',
                                                 'marketId', 'firstUs', 'endUs', 'atUs'))):
                raise ValueError('incomplete evidence')
            row.setdefault('decisionUs', row['firstUs'])
            return self._put('record', row)
        except (ValueError, TypeError, KeyError):
            self.health['invalid'] += 1
            return False

    def snapshot(self, market, books, feed, now, labels=None):
        """No files/network on the caller; quotes are shared across all accounts."""
        with self._snapshot_lock:
            self._snapshot(market, books, feed, now, labels)

    def _snapshot(self, market, books, feed, now, labels):
        try:
            if labels:
                for key, label in labels.items():
                    winner = label.get('winner')
                    if winner in ('UP', 'DOWN') and self._labels.get(key) != winner:
                        if self._put('settle', (key, winner, now)):
                            self._labels[key] = winner
                if len(self._labels) > 1024:
                    self._labels = dict(list(self._labels.items())[-512:])
            if not market or (0 <= now-self._last_frame_us < 250_000):
                return
            self._last_frame_us = now
            if not self._frame_slots.acquire(blocking=False):
                self.health['dropped'] += 1
                return
            try:
                value = dict(marketId=market['marketId'], atUs=now,
                             clockSynced=feed.get('timeSync', {}).get('status') == 'synced',
                             clockGeneration=feed.get('timeSync', {}).get('generation'),
                             books={side: compact_book(books.get(side), now) for side in ('UP', 'DOWN')})
            except Exception:
                self._frame_slots.release()
                raise
            if not self._put('frame', value):
                self._frame_slots.release()
        except Exception:
            self.health['invalid'] += 1

    def flush(self, timeout=5):
        if self.thread is None:
            return False
        done = threading.Event()
        if self._put('flush', done):
            return done.wait(timeout)
        return False

    def close(self):
        if self.closed:
            return
        self.flush()
        self.closed = True
        if self.thread is not None:
            self.thread.join(timeout=5)

    def status(self):
        result = dict(self.health, queueSize=self.messages.qsize(),
                      schemaVersion=1, newDataOnly=True, originalLedgerModified=False)
        result['complete'] = not any(result[k] for k in ('dropped', 'errors', 'invalid', 'outOfOrderSnapshots'))
        return result

    def checkpoint(self, key, value):
        return self._put('checkpoint', (key, value))

    def saved(self, key):
        if not self.path.exists():
            return None
        import sqlite3
        with sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.2) as db:
            row = db.execute('SELECT body FROM meta WHERE key=?', (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def _health_file(self):
        # Also survives an index write failure. No credentials enter this file.
        try:
            if self.directory.is_symlink():
                return
            value = dict(self.status(), updatedNs=time.time_ns())
            path = self.directory / 'health.json'
            temp = self.directory / 'health.pending'
            if not path.is_symlink() and not temp.is_symlink():
                temp.write_text(storage.encoded(value), encoding='utf-8')
                os.replace(temp, path)
        except OSError:
            pass

    def query(self, **filters):
        result = storage.query(self.path, **filters)
        result['runtimeHealth'] = self.status()
        return result

    def _run(self):
        db = None
        try:
            if self.directory.is_symlink():
                raise ValueError('诊断目录不能是符号链接')
            self.directory.mkdir(parents=True, exist_ok=True)
            if self.path.is_symlink():
                raise ValueError('诊断数据库不能是符号链接')
            db = storage.connect(self.path)
            old = db.execute("SELECT body FROM meta WHERE key='health'").fetchone()
            if old:
                previous = json.loads(old[0])
                for key in ('dropped', 'errors', 'invalid', 'outOfOrderSnapshots'):
                    self.health[key] += previous.get(key, 0)
            # A stopped process cannot supply quotes for missed horizons.
            # Do not backfill with current or future prices after a restart.
            for body, in db.execute('SELECT body FROM attempts WHERE pending=1').fetchall():
                attempt = json.loads(body)
                for horizon in HORIZONS:
                    sample = markout(attempt, None, attempt['anchorUs']+(horizon+1)*1_000_000, horizon)
                    sample['flags'].append('process_restarted')
                    storage.point(db, attempt, sample)
            active = {}
            history = deque(maxlen=64)
            latest = {}
            self.health['status'] = 'ready'
            last_commit = time.monotonic()
            dirty = True
            last_frame_clock = None
            while not self.closed or not self.messages.empty():
                try:
                    kind, value = self.messages.get(timeout=.1)
                except queue.Empty:
                    kind, value = 'idle', None
                if kind == 'record':
                    if value.get('anchorUs') and value.get('timeBasis') == 'confirmation_observed' and value.get('referenceMid') is None:
                        frame = next((f for f in reversed(history) if f['marketId'] == value['marketId']
                            and f['clockSynced'] and 0 <= value['anchorUs']-f['atUs'] <= SAMPLE_TOLERANCE_US), None)
                        mid = midpoint(frame['books'].get(value['side'])) if frame else None
                        value['referenceMid'] = str(mid) if mid is not None else None
                    attempt = storage.record(db, value)
                    if attempt and attempt.get('anchorUs'):
                        if attempt['id'] not in active:
                            attempt['_completed'] = {r[0] for r in db.execute(
                                'SELECT horizon FROM points WHERE attempt=?', (attempt['id'],))}
                        else:
                            attempt['_completed'] = active[attempt['id']]['_completed']
                        if len(attempt['_completed']) < len(HORIZONS):
                            if len(active) < 4096 or attempt['id'] in active:
                                active[attempt['id']] = attempt
                            else:
                                self.health['dropped'] += 1
                                for horizon in HORIZONS:
                                    sample = markout(attempt, None, attempt['anchorUs']+(horizon+1)*1_000_000, horizon)
                                    sample['flags'].append('sampler_capacity')
                                    storage.point(db, attempt, sample)
                elif kind == 'settle':
                    storage.settle(db, *value)
                elif kind == 'checkpoint':
                    db.execute('INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET body=excluded.body',
                               (value[0], storage.encoded(value[1])))
                elif kind == 'frame':
                    self._frame_slots.release()
                    key = value['marketId']
                    previous = latest.get(key)
                    rejected = previous and (value['atUs'] < previous['atUs'] or any(
                        (value['books'][side].get(field) or 0) < (previous['books'][side].get(field) or 0)
                        for side in ('UP', 'DOWN') for field in ('sourceUs', 'receivedUs', 'bidSourceUs', 'bidReceivedUs')
                        if value['books'][side].get(field) and previous['books'][side].get(field)))
                    if rejected:
                        self.health['outOfOrderSnapshots'] += 1
                    else:
                        latest[key] = value
                        if len(latest) > 8:
                            latest.pop(next(iter(latest)))
                        history.append(value)
                        last_frame_clock = (value['atUs'], time.monotonic())
                        self._sample(db, active, history, value['atUs'])
                if kind == 'record' and history:
                    self._sample(db, active, history, history[-1]['atUs'])
                if kind == 'idle' and active and last_frame_clock:
                    projected = last_frame_clock[0] + int((time.monotonic()-last_frame_clock[1])*1_000_000)
                    self._sample(db, active, history, projected)
                self.health['processed'] += int(kind not in ('idle', 'flush'))
                dirty = dirty or kind not in ('idle', 'flush') or bool(active)
                if kind == 'flush' or dirty and time.monotonic()-last_commit >= .5 or self.closed:
                    db.execute("INSERT INTO meta VALUES('health',?) ON CONFLICT(key) DO UPDATE SET body=excluded.body",
                               (storage.encoded(self.status()),))
                    db.commit()
                    self._health_file()
                    last_commit = time.monotonic()
                    dirty = False
                if kind == 'flush':
                    value.set()
        except Exception as exc:
            if db is not None:
                db.rollback()
            self.health.update(status='error', errors=self.health['errors']+1,
                               error=f'{type(exc).__name__}: {exc}'[:240])
            self._health_file()
        finally:
            if db is not None:
                db.close()
            if self.health['status'] != 'error':
                self.health['status'] = 'stopped'
                self._health_file()

    @staticmethod
    def _sample(db, active, history, now):
        for key, attempt in list(active.items()):
            completed = attempt['_completed']
            for horizon in HORIZONS:
                if horizon in completed:
                    continue
                target = attempt['anchorUs'] + horizon * 1_000_000
                if now < target:
                    continue
                frame = next((f for f in history if f['marketId'] == attempt['marketId']
                              and target <= f['atUs'] <= target+SAMPLE_TOLERANCE_US), None)
                if frame is None and now <= target+SAMPLE_TOLERANCE_US:
                    continue
                book = frame['books'].get(attempt['side']) if frame else None
                if frame and not frame['clockSynced']:
                    book = dict(book, flags=[*book.get('flags', []), 'clock_unsynced_at_sample'])
                if frame and attempt.get('clockGeneration') and frame.get('clockGeneration') != attempt['clockGeneration']:
                    book = dict(book, flags=[*book.get('flags', []), 'clock_generation_changed'])
                sample = markout(attempt, book, frame['atUs'] if frame else now, horizon)
                storage.point(db, attempt, sample)
                completed.add(horizon)
            if len(completed) == len(HORIZONS):
                active.pop(key, None)
