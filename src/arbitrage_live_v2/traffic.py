"""Passive download counters. Never retain URLs, headers, messages or account IDs."""
from collections import deque
from datetime import date
import json
from threading import Lock
import time

SOURCES = ('polymarket', 'binance', 'books', 'candles', 'clock', 'market', 'account', 'metadata')


def _empty():
    return {key: [0, 0] for key in SOURCES}


class Traffic:
    def __init__(self, directory=None, *, wall=time.time, mono=time.monotonic):
        self.path = directory / 'traffic-v1.json' if directory else None
        self.wall, self.mono = wall, mono
        self.lock = Lock()
        self.started = mono()
        self.day = self._day()
        self.today, self.session = _empty(), _empty()
        self.seconds = deque(maxlen=60)
        self.save_error = False
        self.partial = False
        self.compression = None
        self.standby_reason = self.standby_start = None
        self.standby_total = 0
        if self.path:
            try:
                saved = json.loads(self.path.read_bytes())
                if saved['day'] == self.day:
                    data = {k: saved['today'][k] for k in SOURCES}
                    if not all(isinstance(pair, list) and len(pair) == 2 and
                               all(type(n) is int and 0 <= n < 2**63 for n in pair) for pair in data.values()):
                        raise ValueError
                    self.today = data
                    self.partial = saved.get('partial') is True
            except FileNotFoundError:
                pass
            except (OSError, KeyError, TypeError, ValueError, RecursionError):
                self.partial = True

    def _day(self):
        return int((self.wall() + 8 * 3600) // 86400)

    def _rotate(self):
        day = self._day()
        if self.day != day:
            self.day, self.today, self.partial = day, _empty(), False

    def add(self, source, size, count=1):
        with self.lock:
            self._rotate()
            second = int(self.mono())
            if not self.seconds or self.seconds[-1][0] != second:
                self.seconds.append((second, _empty()))
            for totals in (self.today, self.session, self.seconds[-1][1]):
                totals[source][0] += size
                totals[source][1] += count

    def book_connected(self, ws):
        extensions = getattr(getattr(ws, 'protocol', None), 'extensions', None)
        with self.lock:
            self.compression = None if extensions is None else any(
                getattr(ext, 'name', '') == 'permessage-deflate' for ext in extensions)

    def book_standby(self, reason):
        with self.lock:
            now = self.mono()
            if self.standby_start is not None:
                self.standby_total += max(0, now - self.standby_start)
            self.standby_reason = reason
            self.standby_start = now if reason else None

    def snapshot(self):
        with self.lock:
            self._rotate()
            now = self.mono()
            seconds = min(60, max(1, now - self.started))
            recent = [row for t, row in self.seconds if int(now) - t < 60]
            rows = {k: dict(todayBytes=self.today[k][0], todayCount=self.today[k][1],
                            sessionBytes=self.session[k][0],
                            bytesPerSecond=round(sum(row[k][0] for row in recent) / seconds, 1))
                    for k in SOURCES}
            rate = round(sum(row['bytesPerSecond'] for row in rows.values()), 1)
            standby = self.standby_total + (now - self.standby_start if self.standby_start is not None else 0)
            return dict(day=date.fromordinal(date(1970, 1, 1).toordinal()+self.day).isoformat(),
                        bookCompression=self.compression, standbyReason=self.standby_reason,
                        standbySeconds=int(standby), sessionSeconds=int(now - self.started),
                        sources=rows, seconds=int(seconds), bytesPerSecond=rate,
                        projectedDayBytes=round(rate * 86400) if seconds >= 60 else None,
                        todayBytes=sum(v[0] for v in self.today.values()),
                        sessionBytes=sum(v[0] for v in self.session.values()),
                        partial=self.partial, saveError=self.save_error)

    def save(self):
        # Called on the CLI thread, never the trading loop or a network callback.
        if not self.path:
            return
        with self.lock:
            self._rotate()
            if not any(n or c for n, c in self.today.values()):
                return
            raw = json.dumps(dict(day=self.day, today=self.today, partial=self.partial))
        temp = self.path.with_suffix('.tmp')
        try:
            temp.write_text(raw, encoding='ascii')
            temp.replace(self.path)
            self.save_error = False
        except OSError:
            self.save_error = True

    def connection(self, source):
        from websockets.asyncio.client import ClientConnection
        meter = self

        class CountedConnection(ClientConnection):
            def data_received(self, data):
                # After TLS, before WebSocket decompression, including control frames.
                meter.add(source, len(data), 0)
                super().data_received(data)

        return CountedConnection

    async def public_response(self, response):
        # These clients use buffered requests. httpx caches the body on first read.
        await response.aread()
        path = response.request.url.path
        source = {'/book': 'books', '/api/v3/klines': 'candles', '/time': 'clock',
                  '/api/v3/time': 'clock'}.get(path, 'market')
        self.add(source, response.num_bytes_downloaded)

    def sdk_response(self, response):
        response.read()
        source = 'account' if response.request.url.path.startswith(('/data/', '/balance-allowance', '/order')) else 'metadata'
        self.add(source, response.num_bytes_downloaded)
