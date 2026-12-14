"""One fixed bucket per monotonic second, updated under the feed lock."""

from collections import Counter, deque
import time

from .book_freshness import REASONS


class BookMinute:
    def __init__(self, *, monotonic=time.monotonic):
        self.monotonic = monotonic
        self.rows = deque(maxlen=60)

    def _row(self):
        second = int(self.monotonic())
        if not self.rows or self.rows[-1][0] != second:
            self.rows.append((second, Counter()))
        return self.rows[-1][1]

    def sample(self, valid):
        row = self._row()
        row['samples'] = 1
        row['valid'] = int(valid)

    def delta(self, delay):
        row = self._row()
        row['deltas'] += 1
        row['lastDelayUs'] = delay
        row['maxDelayUs'] = max(delay, row['maxDelayUs'])

    def check(self, reason=None):
        row = self._row()
        if reason is None:
            row['accepted'] += 1
        else:
            row['rejected'] += 1
            row[reason if reason in REASONS else 'shape'] += 1

    def snapshot(self):
        now = int(self.monotonic())
        counts = Counter()
        peak = last = 0
        for second, row in self.rows:
            if now - second >= 60:
                continue
            counts.update(row)
            if row['deltas']:
                last = row['lastDelayUs']
                peak = max(peak, row['maxDelayUs'])
        result = {key: counts[key] for key in ('samples', 'valid', 'deltas', 'accepted', 'rejected')}
        if counts['deltas']:
            result.update(lastDelayUs=last, maxDelayUs=peak)
        result['reasons'] = {key: counts[key] for key in REASONS if counts[key]}
        return result


def public_minute(raw):
    raw = raw if isinstance(raw, dict) else {}
    fields = ('samples', 'valid', 'deltas', 'accepted', 'rejected', 'lastDelayUs', 'maxDelayUs')
    result = {k: raw[k] for k in fields if type(raw.get(k)) is int and 0 <= raw[k] < 2**63}
    reasons = raw.get('reasons')
    result['reasons'] = {k: reasons[k] for k in REASONS if isinstance(reasons, dict)
                         and type(reasons.get(k)) is int and 0 < reasons[k] < 2**63}
    result['reasonLabels'] = {k: REASONS[k] for k in result['reasons']}
    return result
