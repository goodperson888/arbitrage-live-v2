"""Per-process calibrated UTC. Never set the OS clock or patch global time functions."""

from __future__ import annotations

from copy import deepcopy
import threading
import time

from .common import now_us
from .time_sync import REASONS, TOLERANCE_US

MAX_AGE_US = 45_000_000
DRIFT_PPM = 100


class ApplicationClock:
    def __init__(self, *, wall=now_us, monotonic_ns=time.monotonic_ns):
        self.wall, self.monotonic_ns = wall, monotonic_ns
        self.lock = threading.RLock()
        self.anchor_us = self.anchor_ns = None
        self.generation = 0
        self.anchor_evidence = {}
        self.sample_id = 0
        self.sample_ns = None

    def _now(self, mono):
        return self.wall() if self.anchor_us is None else self.anchor_us + max(0, (mono - self.anchor_ns) // 1000)

    def now_us(self):
        with self.lock:
            return self._now(self.monotonic_ns())

    def calibrate(self, measurement):
        """Keep a stable anchor while new evidence bounds it; replace only when needed.

        A replacement creates a generation: feeds and pending sends must discard old
        timing evidence. Failed calibration keeps time advancing but revokes readiness.
        """
        value = deepcopy(measurement)
        with self.lock:
            mono, wall = self.monotonic_ns(), self.wall()
            reason = value["reason"]
            if value["status"] == "synced":
                for sample in value["samples"]:
                    after = sample.get("_afterMonoNs")
                    if after is not None and (mono < after or abs(wall - sample["afterUs"] - (mono - after)//1000) > 50_000):
                        reason = "clock_changed"
                if reason == "ok":
                    lower, upper = value["offsetLowerUs"], value["offsetUpperUs"]
                    applied = self._now(mono) - wall
                    bound = max(abs(lower-applied), abs(upper-applied))
                    if self.anchor_us is None or bound > TOLERANCE_US or mono < self.anchor_ns:
                        self.anchor_evidence = dict(
                            anchorDeltaUs=value['estimatedOffsetUs'] - applied,
                            anchorReason='initial' if self.anchor_us is None else
                            'rollback' if mono < self.anchor_ns else 'correction',
                            previousBoundUs=bound,
                        )
                        applied = value["estimatedOffsetUs"]
                        self.anchor_us, self.anchor_ns = wall + applied, mono
                        self.generation += 1
                        bound = max(abs(lower-applied), abs(upper-applied))
                    value["uncertaintyUs"] = bound
            if reason != "ok":
                value.update(status="unreliable", reason=reason, detail=REASONS[reason])
            self.sample_ns = mono
            self.sample_id += 1
            value.update(self.anchor_evidence, sampleId=self.sample_id)
            value.update(atUs=self._now(mono), localAtUs=wall, generation=self.generation,
                         applied=self.anchor_us is not None, clockBasis="calibrated-utc" if self.anchor_us is not None else "local-unverified",
                         compensationUs=self._now(mono)-wall)
            return value

    def view(self, value, *, at_us=None):
        with self.lock:
            value = deepcopy(value)
            mono = self.monotonic_ns()
            now = self._now(mono) if at_us is None else at_us
            if self.anchor_us is not None:
                value["compensationUs"] = self._now(mono)-self.wall()
            if self.sample_ns is not None:
                age = (mono-self.sample_ns)//1000
                if age < 0 or self.anchor_ns is not None and mono < self.anchor_ns:
                    value.update(status="unreliable", reason="clock_changed", detail=REASONS["clock_changed"])
                elif age > MAX_AGE_US:
                    value.update(status="expired", detail="应用校时证据已过期，等待重新采样；禁止新增交易")
                elif value.get("status") == "synced" and abs(self.wall()-value["localAtUs"]-age) > 50_000:
                    # Some platforms do not advance a monotonic counter through
                    # suspend. A wall/counter discontinuity must revoke readiness
                    # before old evidence can look fresh on resume. Recalibrate
                    # automatically; this does not require the user to set time.
                    value.update(status="unreliable", reason="clock_changed", detail=REASONS["clock_changed"])
                elif value.get("status") == "synced":
                    value["uncertaintyUs"] += (age*DRIFT_PPM+999_999)//1_000_000
                    if value["uncertaintyUs"] > TOLERANCE_US:
                        value.update(status="unreliable", reason="uncertain", detail=REASONS["uncertain"])
            if value.get("atUs") and not 0 <= now-value["atUs"] <= MAX_AGE_US:
                value.update(status="expired", detail="应用校时证据已过期，等待重新采样；禁止新增交易")
            return value
