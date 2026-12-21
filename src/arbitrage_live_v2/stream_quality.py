"""Local-only feed telemetry. Immutable intervals, no message log or worker I/O."""
from collections import deque
from math import ceil
from threading import Lock
from time import monotonic
from typing import NamedTuple


class Sample(NamedTuple):
    at: float
    standby: bool
    valid: bool
    rest: bool
    delay: int | None
    processing: int | None
    late: int | None
    missing: int
    messages: int
    disconnects: int
    failures: int
    retries: int
    rotations: int


def _distribution(values):
    values = sorted(x for x in values if x is not None)
    if not values:
        return {'samples': 0}
    return dict(samples=len(values), p50Us=values[ceil(len(values)*.50)-1],
                p95Us=values[ceil(len(values)*.95)-1], maxUs=values[-1])


class StreamQuality:
    """Feed lock protects writes and freeze(); summarize() runs outside it."""
    def __init__(self, clock=monotonic):
        self.clock = clock
        self.rows = deque(maxlen=3601)
        self._reset()

    def _reset(self):
        self.delay = self.processing = None
        self.messages = self.disconnects = self.failures = self.retries = self.rotations = 0

    def delta(self, delay_us):
        self.delay = max(self.delay or 0, delay_us)

    def processed(self, duration_us):
        self.messages += 1
        self.processing = max(self.processing or 0, duration_us)

    def sample(self, valid, rest, standby):
        now = self.clock()
        elapsed = now - self.rows[-1].at if self.rows else None
        late = max(0, round((elapsed - 1) * 1e6)) if elapsed is not None else None
        self.rows.append(Sample(now, standby, valid, rest, self.delay, self.processing, late,
                                max(0, round(elapsed)-1) if elapsed else 0, self.messages,
                                self.disconnects, self.failures, self.retries, self.rotations))
        self._reset()

    def freeze(self):
        return self.clock(), tuple(self.rows)


def summarize(now, rows):
    result = []
    for seconds in (600, 3600):
        recent = [r for r in rows if r.at > now - seconds]
        active = [r for r in recent if not r.standby]
        valid = sum(r.valid for r in active)
        rest = sum(r.valid and r.rest for r in active)
        result.append(dict(windowSeconds=seconds, samples=len(active), standby=len(recent)-len(active),
                           valid=valid, wsOnly=valid-rest, restAssisted=rest,
                           missingEstimate=sum(min(r.missing, max(0, int(r.at-now+seconds))) for r in recent),
                           messages=sum(r.messages for r in active),
                           disconnects=sum(r.disconnects for r in recent),
                           connectFailures=sum(r.failures for r in recent), retries=sum(r.retries for r in recent),
                           lagRebuilds=sum(r.rotations for r in recent),
                           sellDelay=_distribution(r.delay for r in active),
                           processing=_distribution(r.processing for r in active),
                           samplerLate=_distribution(r.late for r in recent)))
    return result


class SchedulingQuality:
    """Bounded, process-local timing samples, with no order or account identifiers."""

    def __init__(self, clock=monotonic):
        self.clock, self.lock = clock, Lock()
        self.rows = {k: deque(maxlen=2000) for k in ('decision', 'clock', 'wallet', 'blocked')}

    def add(self, kind, *values):
        with self.lock:
            self.rows[kind].append((self.clock(), values))

    def snapshot(self):
        with self.lock:
            cutoff = self.clock() - 1800
            data = {k: [row for at, row in rows if at > cutoff] for k, rows in self.rows.items()}
        return dict(windowSeconds=1800,
                    gridLag=_distribution(x[0] for x in data['decision']),
                    clockLag=_distribution(x[0] for x in data['clock']),
                    clockRequest=_distribution(x[1] for x in data['clock']),
                    walletQueue=_distribution(x[0] for x in data['wallet']),
                    blockedSamples=len(data['blocked']),
                    clockBlocks=sum(x[0] for x in data['blocked']),
                    bookBlocks=sum(x[1] for x in data['blocked']),
                    walletBlocks=sum(x[2] for x in data['blocked']))
