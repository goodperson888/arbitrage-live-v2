"""One bit per sampled UTC second, stored in the ledger transaction without new commits."""
from datetime import datetime, timedelta, timezone

from . import clock_recovery
from .pricing import fresh

FIELDS = ('sampled', 'books', 'clock', 'enabled', 'ready')
MINUTE = 60_000_000
UPSERT = ('INSERT INTO availability VALUES(?,?,?,?,?,?) ON CONFLICT(minute) DO UPDATE SET ' +
          ','.join(f'{key}=({key} & ~excluded.sampled) | excluded.{key}' for key in FIELDS))
ZONE = timezone(timedelta(hours=8))


def record(db, now, snap, config, enabled, ready):
    bit = 1 << (now // 1_000_000 % 60)
    books = all(fresh(snap['books'].get(k), now, config['maxBookAgeUs']) for k in ('UP', 'DOWN'))
    clock = clock_recovery.reliable(snap['feed'].get('timeSync', {}), now, config)
    masks = tuple(bit if valid else 0 for valid in (True, books, clock, enabled, enabled and ready))
    # The latest sample replaces that second after a re-anchor. Do not add two observations.
    db.execute(UPSERT, (now // MINUTE, *masks))


def hourly(db, start, end):
    # Include the seconds whose start lies in [start,end), including partial hours.
    first, stop = (start+999999)//1000000, (end+999999)//1000000
    rows = {}
    for h in range(first//3600, (stop+3599)//3600):
        rows[h] = dict(hour=datetime.fromtimestamp(h*3600, ZONE).strftime('%Y-%m-%d %H:00'),
                       seconds=min(stop, (h+1)*3600)-max(first, h*3600), **dict.fromkeys(FIELDS, 0))
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='availability'").fetchone():
        return list(rows.values())
    for minute, *bits in db.execute('SELECT * FROM availability WHERE minute BETWEEN ? AND ?',
                                    (first//60, (stop-1)//60)):
        left, right = max(0, first-minute*60), min(60, stop-minute*60)
        mask = (1 << right)-(1 << left)
        for name, value in zip(FIELDS, bits):
            rows[minute//60][name] += (value & mask).bit_count()
    return list(rows.values())
