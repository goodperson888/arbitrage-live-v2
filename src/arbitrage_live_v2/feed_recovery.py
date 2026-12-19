"""Bounded public-client recovery; no strategy, account or execution access.

Feed holds its lock when using this policy. Durations use monotonic time so
application clock calibration cannot trigger, delay or falsify a recovery.
"""

from __future__ import annotations

from copy import deepcopy
from math import ceil
import time

VERSION = 4
LAG_US = 3_000_000
LAG_SECONDS = 10
SEVERE_US = 6_000_000
SEVERE_SECONDS = 5
SEVERE_DELTAS = 12
MAX_GAP_SECONDS = 3
MIN_DELTAS = 6
FAILURE_SECONDS = 60
MIN_FAILURES = 3
COOLDOWN_SECONDS = 120
CHECK_SECONDS = 1
CHANNELS = {
    "clock_sync": "公开校时", "binance": "Binance行情 / K线",
    "polymarket_book": "Polymarket市场 / 盘口", "polymarket_fee": "真实费率核验",
    "book_snapshot_up": "UP完整盘口请求", "book_snapshot_down": "DOWN完整盘口请求",
}
NETWORK_FAILURES = {"timeout", "proxy", "connect", "protocol"}
REASONS = {name + "_transport": label + "持续连接失败" for name, label in CHANNELS.items()}
REASONS["manual"] = "用户手动重连公共行情"
REASONS["stream_lag"] = "卖盘增量持续延迟且完整快照未能维持盘口有效"
RESULTS = {"rebuilding", "verifying", "recovered", "failed", "interrupted", "stopped"}


class PublicRecovery:
    def __init__(self, *, monotonic=time.monotonic):
        self.monotonic = monotonic
        self.failures = {}
        self.lag = {}
        self.last_rebuild = None
        self.started = None
        self.active = None
        self.history = []
        self.events = []
        self.automatic_attempts = self.recoveries = self.generation = 0
        self.offline = True

    def observe(self, name, *, success=False, failure=None):
        if name not in CHANNELS:
            return
        if success or failure is not None and failure.get("failureCode") not in NETWORK_FAILURES:
            self.failures.pop(name, None)
        elif failure is not None:
            old = self.failures.get(name, dict(since=self.monotonic(), count=0))
            self.failures[name] = dict(old, count=old["count"] + 1)

    def observe_delta(self, side, source, delay_us):
        # A late delta is evidence of backlog even if a newer REST book wins.
        # Heartbeats, HTTP responses and quiet full books never enter this path.
        if delay_us <= LAG_US:
            self.lag.pop(side, None)
            return
        now = self.monotonic()
        streak = self.lag.get(side)
        if not streak or now - streak['last'] > MAX_GAP_SECONDS:
            self.lag[side] = streak = dict(since=now, last=now, source=source, count=1)
        elif source > streak['source']:
            streak.update(last=now, source=source, count=streak['count'] + 1)
        else:
            return
        if delay_us > SEVERE_US:
            streak.setdefault('severeSince', now)
            streak['severeCount'] = streak.get('severeCount', 0) + 1
        else:
            streak.pop('severeSince', None)
            streak.pop('severeCount', None)

    def sample_validity(self, valid):
        now = self.monotonic()
        for side, streak in self.lag.items():
            if valid.get(side) or now - streak.get('lastSample', now) > 2:
                streak.pop('unavailableSince', None)
            streak['lastSample'] = now
            if not valid.get(side):
                streak.setdefault('unavailableSince', now)

    def due(self, unavailable=(), *, local_only_ready=False):
        now = self.monotonic()
        if self.last_rebuild is not None and now - self.last_rebuild < COOLDOWN_SECONDS:
            return None
        for name, value in self.failures.items():
            if value["count"] >= MIN_FAILURES and now - value["since"] >= FAILURE_SECONDS:
                return name + "_transport"
        for side in unavailable:
            value = self.lag.get(side)
            if not value or now - value['last'] > MAX_GAP_SECONDS:
                continue
            # The fast path may only rotate an established subscription, never
            # escalate to a full reset or interrupt an effective REST fallback.
            if (local_only_ready and not self.active and value.get('severeCount', 0) >= SEVERE_DELTAS
                    and value['last'] - value['severeSince'] >= SEVERE_SECONDS
                    and now - value.get('unavailableSince', now) >= SEVERE_SECONDS):
                return 'stream_lag'
            if value['count'] >= MIN_DELTAS and value['last'] - value['since'] >= LAG_SECONDS:
                return 'stream_lag'
        return None

    def _finish(self, result, at_us):
        if self.active is None:
            return
        self.active.update(result=result, finishedUs=at_us,
                           durationMs=max(0, round((self.monotonic() - self.started) * 1000)))
        self.events.append(deepcopy(self.active))
        self.events = self.events[-16:]
        self.active = None

    def begin(self, source, reason, at_us, *, scope='public'):
        if source not in {"manual", "automatic"} or reason not in REASONS:
            raise ValueError("unsupported public recovery reason")
        self._finish("failed" if source == "automatic" else "interrupted", at_us)
        self.started = self.last_rebuild = self.monotonic()
        self.offline = False
        if source == "automatic":
            self.automatic_attempts += 1
        record = dict(id=(self.history[-1]["id"] + 1 if self.history else 1), source=source,
                      reasonCode=reason, requestedUs=at_us, result="rebuilding", scope=scope)
        self.history = (self.history + [record])[-8:]
        self.active = record
        self.events.append(deepcopy(record))
        self.events = self.events[-16:]

    def session_started(self):
        self.offline = False
        self.generation += 1
        self.failures.clear()
        self.lag.clear()
        if self.active:
            self.active["result"] = "verifying"

    def recovered(self, at_us):
        if self.active:
            self.recoveries += 1
            self._finish("recovered", at_us)

    def stopped(self, at_us):
        self.offline = True
        self._finish("stopped", at_us)

    def take_events(self):
        result, self.events = self.events, []
        return result

    def snapshot(self):
        now = self.monotonic()
        cooldown = 0 if self.last_rebuild is None else max(0, ceil(COOLDOWN_SECONDS - (now - self.last_rebuild)))
        status = ("offline" if self.offline else "rebuilding" if self.active and self.active["result"] == "rebuilding"
                  else "cooldown" if self.failures and cooldown else "retrying" if self.failures
                  else "verifying" if self.active else "recovered" if self.recoveries else "monitoring")
        return dict(version=VERSION, enabled=True, status=status, generation=self.generation,
                    awaitingEvidence=self.active is not None,
                    automaticAttempts=self.automatic_attempts, recoveries=self.recoveries,
                    failureThresholdSeconds=FAILURE_SECONDS, minimumFailures=MIN_FAILURES,
                    cooldownSeconds=COOLDOWN_SECONDS, cooldownRemainingSeconds=cooldown,
                    failures=[dict(channel=name, consecutiveFailures=v["count"],
                                   durationSeconds=max(0, int(now - v["since"])))
                              for name, v in self.failures.items()],
                    recent=deepcopy(self.history))


def public_view(raw):
    """Allowlist diagnostic fields even when a caller supplies a damaged value."""
    from .feed_health import public_channel

    raw = raw if isinstance(raw, dict) else {}
    integers = ("version", "generation", "automaticAttempts", "recoveries", "failureThresholdSeconds",
                "minimumFailures", "cooldownSeconds", "cooldownRemainingSeconds")
    result = {k: raw[k] for k in integers if type(raw.get(k)) is int and 0 <= raw[k] < 2**63}
    result.update(enabled=raw.get("enabled") is True, awaitingEvidence=raw.get("awaitingEvidence") is True,
                  status=raw.get("status") if raw.get("status") in {
                      "offline", "monitoring", "retrying", "cooldown", "rebuilding", "verifying", "recovered"
                  } else "monitoring", failures=[], recent=[])
    for item in raw.get("failures", [])[:len(CHANNELS)]:
        if isinstance(item, dict) and item.get("channel") in CHANNELS:
            values = public_channel(item)
            result["failures"].append(dict(channel=item["channel"], **{
                k: values[k] for k in ("consecutiveFailures",) if k in values}, **{
                k: item[k] for k in ("durationSeconds",)
                if type(item.get(k)) is int and 0 <= item[k] < 2**63}))
    for item in raw.get("recent", [])[-8:]:
        if (not isinstance(item, dict) or item.get("source") not in {"manual", "automatic"}
                or item.get("reasonCode") not in REASONS):
            continue
        record = {k: item[k] for k in ("id", "requestedUs", "finishedUs", "durationMs")
                  if type(item.get(k)) is int and 0 <= item[k] < 2**63}
        record.update(source=item["source"], reasonCode=item["reasonCode"],
                      scope='book' if item.get('scope') == 'book' else 'public',
                      reason=REASONS[item["reasonCode"]],
                      result=item.get("result") if item.get("result") in RESULTS else "verifying")
        result["recent"].append(record)
    return result
