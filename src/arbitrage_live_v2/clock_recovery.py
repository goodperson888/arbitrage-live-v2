"""Volatile interlock. It can block sends but can never grant live authority."""

from dataclasses import dataclass, field
import time

from .pricing import fresh

MAX_STEP_US = 1_000_000
REQUIRED = 2


def normal_correction(sync, previous):
    step = sync.get('anchorDeltaUs')
    return (sync.get('generation') == previous + 1 and sync.get('anchorReason') == 'correction'
            and type(step) is int and abs(step) < MAX_STEP_US)


def reliable(sync, now, config):
    return (sync.get('status') == 'synced' and 0 <= now - sync.get('atUs', 0) <= 45_000_000
            and 0 <= sync.get('uncertaintyUs', 1_000_001) <= min(500_000, config['maxClockUs']))


@dataclass
class Hold:
    since: int
    generation: int
    count: int = 0
    sample: int = 0
    last_at: int = 0
    first_at: int = 0
    reason: str = '等待可靠校时'

    started_ns: int = field(default_factory=lambda: time.monotonic_ns())
    adjustments: int = 0

    def restart(self, generation):
        # Keep elapsed time but require all market/account evidence in the new generation.
        return Hold(self.since, generation, started_ns=self.started_ns, adjustments=self.adjustments + 1)

    def timing(self):
        return dict(sinceUs=self.since, durationUs=(time.monotonic_ns()-self.started_ns)//1000,
                    adjustments=self.adjustments)

    def observe(self, sync, now, config):
        seq = sync.get('sampleId', 0)
        at = sync.get('atUs', 0)
        if (not reliable(sync, now, config) or sync.get('generation') != self.generation
                or type(seq) is not int or seq <= 0):
            self.count = 0
            self.sample = seq
        elif seq != self.sample:
            if seq != self.sample + 1 or not 0 < at - self.last_at <= 45_000_000:
                self.count = 0
            if not self.count:
                self.first_at = at
            self.count = min(REQUIRED, self.count + 1)
            self.sample, self.last_at = seq, at
        if self.count < REQUIRED:
            self.reason = f'等待连续两次校时通过（{self.count}/{REQUIRED}）'
            return False
        return True

    def market_ready(self, snap, now):
        for item in (snap['books'].get('UP'), snap['books'].get('DOWN'), snap['feed'].get('spot')):
            if (not fresh(item, now) or item.get('clockGeneration') != self.generation
                    or item['receivedUs'] < self.first_at):
                self.reason = '等待同一时间基准下的新盘口和现货行情'
                return False
        if (snap.get('fee') or {}).get('atUs', 0) < self.first_at:
            self.reason = '等待重新核验费率'
            return False
        return True

    def view(self):
        return dict(**self.timing(), generation=self.generation, passed=self.count, required=REQUIRED,
                    reason=self.reason, lastSampleUs=self.last_at, manualThresholdUs=MAX_STEP_US)
