"""Monotonic retry policy and bounded, local-only stream measurements."""
from collections import deque
from threading import Lock
import time

from .feed_health import FAILURES

WINDOW = 1800


class StreamRetry:
    def __init__(self):
        self.delay = 1
        self.previous = None

    def sample(self, valid, now):
        # Called by the 1 Hz sampler, never by PING/PONG or REST requests.
        if valid and self.previous is not None and .8 <= now - self.previous <= 2:
            self.delay = 1
        self.previous = now if valid else None

    def failure(self):
        self.previous = None
        wait = self.delay
        self.delay = min(30, wait * 2)
        return wait


class StreamHealth:
    """Feed owns mutations under its lock. Expose only counters and fixed codes."""
    def __init__(self, monotonic=time.monotonic):
        self.now = monotonic
        self.samples = deque(maxlen=WINDOW + 1)
        self.checks = deque(maxlen=WINDOW * 5)
        self.errors = deque(maxlen=WINDOW + 1)
        self.pending = None

    def failed(self, at_us, exc, code, connected, wait):
        now = self.now()
        if self.pending is None:
            self.pending = (now, [])
        close = getattr(getattr(exc, 'rcvd', None), 'code', None)
        item = dict(atUs=at_us, failure=FAILURES[code], connected=connected, retryMs=round(wait * 1000))
        if isinstance(close, int) and 1000 <= close <= 4999:
            item['closeCode'] = int(close)
        self.errors.append((now, item))
        self.pending[1].append(item)

    def finish(self, recovered=False):
        if self.pending is None:
            return
        since, attempts = self.pending
        for item in attempts:
            item['result'] = 'recovered' if recovered else 'ended'
        if recovered:
            attempts[0]['durationMs'] = round((self.now() - since) * 1000)
        self.pending = None

    def sample(self, valid):
        self.samples.append((self.now(), valid))
        if valid:
            self.finish(True)

    def check(self, accepted):
        self.checks.append((self.now(), accepted))

    def snapshot(self):
        cutoff = self.now() - WINDOW
        for rows in (self.samples, self.checks, self.errors):
            while rows and rows[0][0] <= cutoff:
                rows.popleft()
        errors = [row for _, row in self.errors]
        times = [r['durationMs'] for r in errors if 'durationMs' in r]
        return dict(samples=len(self.samples), valid=sum(v for _, v in self.samples),
                    checks=len(self.checks), accepted=sum(v for _, v in self.checks),
                    disconnects=sum(r['connected'] for r in errors), connectFailures=sum(not r['connected'] for r in errors),
                    recoveries=len(times), averageMs=round(sum(times)/len(times)) if times else None,
                    longestMs=max(times, default=None), recent=[dict(r) for r in errors[-8:]])


class SignalBlocks:
    """Count live decision seconds, deduplicate rounds, exclude manual orders."""
    def __init__(self, monotonic=time.monotonic):
        self.now = monotonic
        self.rows = deque(maxlen=3600 * 2 + 2)
        self.lock = Lock()

    def record(self, instance, market, at_us, *, sent=False):
        if not market or type(market.get('startUs')) is not int:
            return
        with self.lock:
            key = (instance, market['startUs'])
            row = (key, at_us // 1_000_000, sent)
            if not self.rows or self.rows[-1][1:] != row:
                self.rows.append((self.now(), *row))

    def snapshot(self, seconds=WINDOW):
        with self.lock:
            now = self.now()
            cutoff = now - 3600
            while self.rows and self.rows[0][0] <= cutoff:
                self.rows.popleft()
            rows = [r for r in self.rows if r[0] > now - seconds]
        blocked = {(key, sec) for _, key, sec, sent in rows if not sent}
        submitted = {key for _, key, _, sent in rows if sent}
        return dict(blockedSeconds=len(blocked), unsentRounds=len({k for k, _ in blocked} - submitted))
