"""Bounded monotonic execution measurements; never used to make trading decisions."""

from collections import OrderedDict
from copy import deepcopy
from math import ceil
import threading
import time

VERSION = 1
PAIRS = {
    "recognitionToQueueUs": ("identified", "queued"),
    "queueUs": ("queued", "workerStarted"),
    "signReviewUs": ("workerStarted", "prepareStarted"),
    "signLoadUs": ("workerStarted", "signLoaded"),
    "finalLoadUs": ("reviewStarted", "finalLoaded"),
    "metadataRefreshUs": ("refreshStarted", "refreshEnded"),
    "recognitionToBlockUs": ("identified", "blocked"),
    "prepareUs": ("prepareStarted", "prepared"),
    "finalReviewUs": ("reviewStarted", "reviewed"),
    "recognitionToSendUs": ("identified", "transportStarted"),
    "httpResponseUs": ("transportStarted", "transportReturned"),
    "recognitionToResponseUs": ("identified", "transportReturned"),
}
OUTCOMES = {"pending", "acknowledged", "rejected", "unknown", "abandoned"}


class ExecutionTiming:
    def __init__(self, *, monotonic_ns=time.perf_counter_ns):
        self.now = monotonic_ns
        self._items, self._lock = OrderedDict(), threading.Lock()
        self._public = OrderedDict()

    def begin(self, key, identified_ns=None):
        with self._lock:
            self._items[key] = {"identified": self.now() if identified_ns is None else identified_ns}
            while len(self._items) > 128:
                self._items.popitem(last=False)

    def mark(self, key, stage):
        with self._lock:
            if key in self._items:
                self._items[key].setdefault(stage, self.now())

    def snapshot(self, key, outcome="pending"):
        with self._lock:
            item = dict(self._items.get(key, {}))
        durations = {name: (item[end] - item[start]) // 1000 for name, (start, end) in PAIRS.items()
                     if start in item and end in item and item[end] >= item[start]}
        result = dict(schemaVersion=VERSION, clock="monotonic", durations=durations,
                    outcome=outcome if outcome in OUTCOMES else "pending",
                    scope="local_observation; response_is_not_fill_confirmation")
        with self._lock:
            self._public[key] = deepcopy(result)
            while len(self._public) > 100:
                self._public.popitem(last=False)
        return result

    def public_summary(self):
        with self._lock:
            values = deepcopy(list(self._public.values()))
        return summary([dict(executionTiming=value) for value in values])


def summary(orders):
    """Export durations only, without order IDs, amounts, markets or account data."""
    # Store's working set may append an older order for a still-open position.
    # Preserve stable insertion order for in-memory samples without wall timestamps.
    orders = sorted(orders, key=lambda o: o.get("createdUs", 0))
    samples = [o.get("executionTiming") for o in orders]
    samples = [s for s in samples if isinstance(s, dict) and s.get("schemaVersion") == VERSION][-100:]
    statistics = {}
    for key in PAIRS:
        values = sorted(s.get("durations", {}).get(key) for s in samples
                        if type(s.get("durations", {}).get(key)) is int
                        and 0 <= s["durations"][key] < 86_400_000_000)
        if values:
            statistics[key] = dict(samples=len(values), p50Us=values[ceil(len(values)*.5)-1],
                                   p95Us=values[ceil(len(values)*.95)-1], maxUs=values[-1])
    latest = samples[-1] if samples else None
    return dict(policyVersion=VERSION, sampleCount=len(samples), statistics=statistics,
                latest=None if latest is None else dict(
                    outcome=latest.get("outcome") if latest.get("outcome") in OUTCOMES else "pending",
                    durations={k: v for k, v in latest.get("durations", {}).items()
                               if k in PAIRS and type(v) is int and 0 <= v < 86_400_000_000}),
                decisionIntervalUs=1_000_000, browserIntervalUs=2_000_000,
                scope="bounded_local_samples; no_exchange_arrival_or_fill_latency")
