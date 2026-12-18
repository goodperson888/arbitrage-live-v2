"""Volatile interlock. It can block sends but can never grant live authority."""

from dataclasses import dataclass, field
import time

from .pricing import fresh

MAX_STEP_US = 1_000_000
REQUIRED = 2
STAGES = {'clock': '等待连续两次校时通过', 'book_UP': '等待新 UP 盘口', 'book_DOWN': '等待新 DOWN 盘口',
          'spot': '等待新现货行情', 'fee': '等待重新核验费率', 'wallet': '等待余额、授权和外部挂单复核',
          'data': '等待策略指标或开盘数据', 'atr': '等待已收盘 ATR 预热', 'candles': '等待分钟线补齐',
          'orders': '等待未决订单或意图核对', 'checks': '等待其他交易条件复核', 'resumed': '复核通过，等待新机会'}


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
    stage: str = 'clock'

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
            self.stage = 'clock'
            self.reason = f'等待连续两次校时通过（{self.count}/{REQUIRED}）'
            return False
        return True

    def market_ready(self, snap, now):
        for stage, item in (('book_UP', snap['books'].get('UP')), ('book_DOWN', snap['books'].get('DOWN')),
                            ('spot', snap['feed'].get('spot'))):
            if (not fresh(item, now) or item.get('clockGeneration') != self.generation
                    or item['receivedUs'] < self.first_at):
                self.stage, self.reason = stage, STAGES[stage]
                return False
        if (snap.get('fee') or {}).get('atUs', 0) < self.first_at:
            self.stage, self.reason = 'fee', STAGES['fee']
            return False
        return True

    def view(self):
        return dict(**self.timing(), generation=self.generation, passed=self.count, required=REQUIRED,
                    reason=self.reason, stage=self.stage, lastSampleUs=self.last_at, manualThresholdUs=MAX_STEP_US)
