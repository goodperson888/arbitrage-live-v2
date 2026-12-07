"""Deterministic incremental Wilder ATR and confirmed Supertrend features."""
import math

MINUTE = 60 * 1_000_000


class Trend:
    def __init__(self, period=14, factor=3., state=None):
        self.period, self.factor = period, factor
        self.s = state or dict(previous=None, seed=[], atr=None, upper=None,
                               lower=None, direction=None, confirmed=False)

    def push(self, bar):
        s, previous = self.s, self.s['previous']
        if previous and previous['endUs'] != bar['openUs']:
            self.__init__(self.period, self.factor)
            s, previous = self.s, None
        tr = bar['high'] - bar['low']
        if previous:
            tr = max(tr, abs(bar['high'] - previous['close']), abs(bar['low'] - previous['close']))
        if s['atr'] is None:
            s['seed'].append(tr)
            if len(s['seed']) == self.period:
                s['atr'] = math.fsum(s['seed']) / self.period
        else:
            s['atr'] = (s['atr'] * (self.period - 1) + tr) / self.period
        flip = None
        if s['atr'] is not None:
            middle = (bar['high'] + bar['low']) / 2
            upper, lower = middle + self.factor * s['atr'], middle - self.factor * s['atr']
            s['upper'] = upper if s['upper'] is None or upper < s['upper'] or previous['close'] > s['upper'] else s['upper']
            s['lower'] = lower if s['lower'] is None or lower > s['lower'] or previous['close'] < s['lower'] else s['lower']
            old = s['direction']
            if old is None:
                s['direction'] = 'DOWN'
            elif old == 'DOWN' and bar['close'] > s['upper']:
                s['direction'] = 'UP'
            elif old == 'UP' and bar['close'] < s['lower']:
                s['direction'] = 'DOWN'
            if old is not None and old != s['direction']:
                flip, s['confirmed'] = s['direction'], True
        s['previous'] = dict(bar)
        return dict(barEndUs=bar['endUs'], close=bar['close'], atr=s['atr'],
                    direction=s['direction'] if s['confirmed'] and s['atr'] and s['atr'] > 0 else None,
                    flip=flip if s['atr'] and s['atr'] > 0 else None)


class FeatureState:
    """In-memory closed-minute aggregation and causal ATR/Supertrend/EMA state.

    Hosts serialize calls, retain receipt timestamps, warm from closed candles,
    and persist state. No lock, disk, REST request or current wall clock is used.
    """
    def __init__(self):
        self.trends = {(tf, period, factor): Trend(period, factor)
                       for tf in (1, 5, 15) for period in (14,)
                       for factor in (1.5, 2., 3.)}
        self.trends[(1, 10, 3.)] = Trend(10, 3.)
        self.rows, self.ema = {}, {}
        self.ema_state = {tf: dict(seed=[], value=None, previousEnd=None) for tf in (15, 60)}
        self.last_end = {tf: 0 for tf in (1, 5, 15, 60)}
        self.minutes, self.five = {}, {}

    def _push(self, tf, bar, received):
        if bar['endUs'] <= self.last_end[tf]:
            return
        for (frame, period, factor), trend in self.trends.items():
            if frame == tf:
                key = f'{tf}:{period}:{factor:g}'
                row = {**trend.push(bar), 'receivedUs': received, 'timeframe': tf}
                self.rows[key] = (self.rows.get(key, []) + [row])[-3:]
        if tf in self.ema_state:
            s = self.ema_state[tf]
            if s['previousEnd'] != bar['openUs']:
                s = dict(seed=[], value=None, previousEnd=None)
            previous = s['value']
            if previous is None:
                s['seed'].append(bar['close'])
                if len(s['seed']) == 20:
                    s['value'] = math.fsum(s['seed']) / 20
            else:
                s['value'] += 2 / 21 * (bar['close'] - s['value'])
            ready = previous is not None and s['value'] is not None
            direction = ('UP' if bar['close'] > s['value'] else 'DOWN' if bar['close'] < s['value'] else None) if ready else None
            row = dict(barEndUs=bar['endUs'], receivedUs=received, direction=direction,
                       value=s['value'], close=bar['close'], timeframe=tf)
            self.ema[str(tf)] = (self.ema.get(str(tf), []) + [row])[-3:]
            s['previousEnd'], self.ema_state[tf] = bar['endUs'], s
        self.last_end[tf] = bar['endUs']
        if tf == 5:
            self.five[str(bar['openUs'])] = {**bar, 'receivedUs': received}
            self.five = dict(sorted(self.five.items(), key=lambda x: int(x[0]))[-32:])

    def accept_bar(self, bar, received):
        """Accept one closed 1-minute candle and its actual receipt timestamp."""
        self.minutes[str(bar['openUs'])] = dict(bar)
        self.minutes = {k: v for k, v in self.minutes.items() if int(k) >= bar['openUs'] - 61 * MINUTE}
        self._push(1, bar, received)
        for tf in (5, 15, 60):
            if bar['endUs'] % (tf * MINUTE):
                continue
            start = bar['endUs'] - tf * MINUTE
            rows = [self.minutes.get(str(start + i * MINUTE)) for i in range(tf)]
            if all(rows):
                merged = dict(openUs=start, endUs=bar['endUs'], open=rows[0]['open'],
                              close=rows[-1]['close'], high=max(r['high'] for r in rows),
                              low=min(r['low'] for r in rows))
                self._push(tf, merged, received)
