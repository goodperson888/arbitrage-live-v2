"""Independent SQLite diagnostics with incremental opportunity rollups."""
from copy import deepcopy
from decimal import Decimal
import json
import sqlite3

from .contract import VERSION, attempt_id, bins, decimal, identity, opportunity_id


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def connect(path):
    db = sqlite3.connect(path, timeout=.2)
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA synchronous=NORMAL')
    db.executescript('''
      CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, body TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS opportunities(id TEXT PRIMARY KEY, source TEXT, account TEXT,
        mode TEXT, market TEXT, end_us INTEGER, body TEXT NOT NULL);
      CREATE INDEX IF NOT EXISTS opportunities_market ON opportunities(market);
      CREATE TABLE IF NOT EXISTS attempts(id TEXT PRIMARY KEY, opportunity TEXT,
        source TEXT, account TEXT, mode TEXT, at_us INTEGER, body TEXT NOT NULL, pending INTEGER NOT NULL);
      CREATE INDEX IF NOT EXISTS attempts_account ON attempts(source,account,at_us DESC);
      CREATE INDEX IF NOT EXISTS attempts_sampling ON attempts(pending);
      CREATE INDEX IF NOT EXISTS attempts_time ON attempts(at_us DESC);
      CREATE TABLE IF NOT EXISTS points(attempt TEXT, horizon INTEGER, body TEXT NOT NULL,
        PRIMARY KEY(attempt,horizon));
      CREATE TABLE IF NOT EXISTS summaries(id TEXT PRIMARY KEY, source TEXT, account TEXT,
        mode TEXT, body TEXT NOT NULL);
      CREATE INDEX IF NOT EXISTS summaries_account ON summaries(source,account);
      CREATE TABLE IF NOT EXISTS seen(id TEXT PRIMARY KEY);
      CREATE TABLE IF NOT EXISTS labels(market TEXT PRIMARY KEY, winner TEXT, at_us INTEGER);
    ''')
    old = db.execute("SELECT body FROM meta WHERE key='schemaVersion'").fetchone()
    if old and json.loads(old[0]) != VERSION:
        raise ValueError('执行诊断版本不兼容；原交易账本不受影响')
    db.execute("INSERT OR IGNORE INTO meta VALUES('schemaVersion',?)", (encoded(VERSION),))
    db.commit()
    return db


def _read(db, table, key):
    row = db.execute(f'SELECT body FROM {table} WHERE id=?', (key,)).fetchone()
    return json.loads(row[0]) if row else None


def _contribution(opp):
    if not opp:
        return {}
    settled, filled = opp.get('won') is not None, bool(opp.get('filled'))
    return dict(opportunities=1, submittedOpportunities=int(bool(opp.get('submitted'))),
                checkRejectedOpportunities=int(bool(opp.get('checkRejected'))),
                noFillOpportunities=int(bool(opp.get('noFill'))), filledOpportunities=int(filled),
                settledSignals=int(settled), signalWins=int(opp.get('won') is True),
                filledSettled=int(settled and filled), filledWins=int(settled and filled and opp['won']),
                unfilledSettled=int(settled and not filled),
                unfilledSignalWins=int(settled and not filled and opp['won']),
                netPnl=decimal(opp.get('netPnl')) or Decimal(0),
                unitPnl=decimal(opp.get('unitPnl')) or Decimal(0),
                unitPnlSamples=int(opp.get('unitPnl') is not None))


def _add(target, delta):
    for key, value in delta.items():
        previous = target.get(key, 0)
        if isinstance(value, Decimal) or isinstance(previous, str):
            target[key] = str((decimal(previous) or Decimal(0)) + value)
        else:
            target[key] = previous + value


def _change_summary(db, before, after):
    key = identity(after['source'], after['accountId'], after['mode'], after.get('definitionHash'))
    summary = _read(db, 'summaries', key) or dict(
        source=after['source'], accountId=after['accountId'], mode=after['mode'],
        strategyId=after['strategyId'], definitionHash=after.get('definitionHash'),
        firstUs=after['firstUs'], lastUs=after['firstUs'], counts={}, strata={}, markouts={})
    previous, current = _contribution(before), _contribution(after)
    delta = {name: value - previous.get(name, 0) for name, value in current.items()}
    _add(summary['counts'], delta)
    cell = '|'.join((after['side'], after['priceBin'], after['remainingBin']))
    _add(summary['strata'].setdefault(cell, {}), delta)
    # Freeze attributes on the first observation. Retries and revised outcomes
    # change the contribution, never the number of independent opportunities.
    if after.get('entryStudy'):
        extra = {k:int(bool(after.get(k))) - int(bool((before or {}).get(k)))
                 for k in ('resizeRejected', 'executionShallow', 'hasIntent')}
        extra['waitCount'] = int('waitUs' in after) - int('waitUs' in (before or {}))
        extra['waitUs'] = after.get('waitUs',0) - (before or {}).get('waitUs',0)
        for field in ('move1','move3','move5','level'):
            group = after['entryStudy'].get(field)
            if group is None:
                continue
            stats = summary.setdefault('entryStudy', {}).setdefault(field, {}).setdefault(group, {})
            _add(stats, {k:delta[k] for k in ('opportunities','submittedOpportunities','filledOpportunities',
                'filledSettled','filledWins','unfilledSettled','unfilledSignalWins','netPnl')})
            if field == 'level':
                _add(stats, extra)
    summary['lastUs'] = max(summary['lastUs'], after.get('updatedUs', after['firstUs']))
    db.execute('INSERT INTO summaries VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body',
               (key, after['source'], after['accountId'], after['mode'], encoded(summary)))


RANK = dict(attempt=1, encoded=2, abandoned=3, unknown=4, no_fill=5, venue_rejected=5, filled=6)


def record(db, row):
    """Return a newly/previously filled attempt for bounded forward sampling."""
    event_id = row.get('eventId') or identity(row)
    if not db.execute('INSERT OR IGNORE INTO seen VALUES(?)', (event_id,)).rowcount:
        return None
    key = opportunity_id(row)
    before = _read(db, 'opportunities', key)
    price_bin, remaining_bin = bins(row.get('referenceAsk'), (row['endUs']-row['firstUs']) / 1e6)
    opp = deepcopy(before) if before else {
        name: row.get(name) for name in ('source', 'accountId', 'strategyId', 'definitionHash',
            'mode', 'marketId', 'side', 'sizing', 'budget', 'step', 'firstUs', 'endUs')}
    opp.update(id=key, priceBin=opp.get('priceBin', price_bin),
               remainingBin=opp.get('remainingBin', remaining_bin), updatedUs=row['atUs'])
    kind = row['kind']
    if not before and row.get('mode') == 'paper' and 'move1' in row:
        opp['entryStudy'] = {f'move{s}':row.get(f'move{s}', '缺测') for s in (1,3,5)}
        if row.get('sizing') == 'martin11' and type(row.get('step')) is int and 0 <= row['step'] <= 10:
            opp['entryStudy']['level'] = str(2**row['step'])
    if opp.get('entryStudy'):
        if kind == 'attempt':
            opp['hasIntent'] = True
        for field in ('resizeRejected', 'executionShallow'):
            if row.get(field):
                opp[field] = True
        if kind == 'filled' and row.get('anchorUs') and row['anchorUs'] >= opp['firstUs']:
            opp.setdefault('waitUs', row['anchorUs']-opp['firstUs'])
    if kind in ('checked_rejected', 'venue_rejected') or row.get('checkRejected'):
        opp.update(checkRejected=True, lastReason=row.get('reason'))
    if kind in ('encoded', 'no_fill', 'filled', 'unknown', 'venue_rejected'):
        # Paper ATTEMPT is an intent, not a submission to a real venue.
        opp['submitted'] = True
    if kind == 'no_fill':
        opp['noFill'] = True
    filled = None
    if kind in RANK:
        aid = row.get('attemptId') or attempt_id(row)
        previous = _read(db, 'attempts', aid)
        attempt = deepcopy(previous) if previous else dict(id=aid, opportunityId=key,
            quantity=None, cost=None, fee=None, vwap=None, referenceMid=None,
            anchorUs=None, timeBasis=None, exchangeExecutionUs=None)
        stale_status = previous and RANK[kind] < RANK.get(previous['status'], 0)
        for field, value in row.items():
            if stale_status and field in ('quantity', 'cost', 'fee', 'vwap', 'anchorUs', 'timeBasis'):
                continue
            if value is not None and field not in ('kind', 'eventId'):
                attempt[field] = value
        if not previous or RANK[kind] >= RANK.get(previous['status'], 0):
            attempt['status'] = kind
        if previous and previous.get('anchorUs'):
            for field in ('anchorUs', 'timeBasis', 'referenceMid'):
                attempt[field] = previous.get(field)
        complete = db.execute('SELECT count(*) FROM points WHERE attempt=?', (aid,)).fetchone()[0] == 4
        db.execute('INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body,pending=excluded.pending',
                   (aid, key, row['source'], row['accountId'], row['mode'], row['decisionUs'], encoded(attempt),
                    int(attempt['status'] == 'filled' and not complete)))
        if attempt['status'] == 'filled':
            opp['filled'] = True
            opp['quantity'], opp['cost'] = attempt.get('quantity'), attempt.get('cost')
            if opp.get('won') is not None:
                _settled_money(opp)
            filled = attempt
    label = db.execute('SELECT winner FROM labels WHERE market=?', (row['marketId'],)).fetchone()
    if label:
        opp.update(winner=label[0], won=opp['side'] == label[0])
        if opp.get('filled'):
            _settled_money(opp)
    db.execute('INSERT INTO opportunities VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body',
               (key, row['source'], row['accountId'], row['mode'], row['marketId'], row['endUs'], encoded(opp)))
    _change_summary(db, before, opp)
    return filled


def _settled_money(opp):
    q, cost = decimal(opp.get('quantity')), decimal(opp.get('cost'))
    if q is not None and q > 0 and cost is not None:
        pnl = (q if opp['won'] else Decimal(0)) - cost
        opp.update(netPnl=str(pnl), unitPnl=str(pnl / q))


def settle(db, market_id, winner, now):
    if winner not in ('UP', 'DOWN'):
        return
    db.execute('INSERT INTO labels VALUES(?,?,?) ON CONFLICT(market) DO UPDATE SET winner=excluded.winner,at_us=excluded.at_us',
               (market_id, winner, now))
    rows = db.execute('SELECT id,body FROM opportunities WHERE market=?', (market_id,)).fetchall()
    for key, body in rows:
        before = json.loads(body)
        if before.get('winner') == winner:
            continue
        opp = dict(before, winner=winner, won=before['side'] == winner, updatedUs=now)
        if opp.get('filled'):
            _settled_money(opp)
        db.execute('UPDATE opportunities SET body=? WHERE id=?', (encoded(opp), key))
        _change_summary(db, before, opp)


def point(db, attempt, sample):
    if not db.execute('INSERT OR IGNORE INTO points VALUES(?,?,?)',
                      (attempt['id'], sample['horizonSeconds'], encoded(sample))).rowcount:
        return
    key = identity(attempt['source'], attempt['accountId'], attempt['mode'], attempt.get('definitionHash'))
    summary = _read(db, 'summaries', key)
    if summary is None:
        return
    group = f"{sample['horizonSeconds']}|{sample['timeBasis']}"
    stats = summary['markouts'].setdefault(group, dict(observed=0, missing=0, negative=0,
                                                     midChangeSum='0', midChangeSamples=0))
    stats[sample['status']] += 1
    change = decimal(sample.get('midChange'))
    if change is not None:
        _add(stats, dict(midChangeSum=change, midChangeSamples=1, negative=int(change < 0)))
    db.execute('UPDATE summaries SET body=? WHERE id=?', (encoded(summary), key))
    if db.execute('SELECT count(*) FROM points WHERE attempt=?', (attempt['id'],)).fetchone()[0] == 4:
        db.execute('UPDATE attempts SET pending=0 WHERE id=?', (attempt['id'],))


def query(path, *, source='', account='', page=1, page_size=20):
    if type(page) is not int or page < 1 or page_size not in (20, 50):
        raise ValueError('诊断分页参数无效')
    if not path.exists():
        return dict(schemaVersion=VERSION, status='not_started', groups=[], items=[], total=0,
                    page=page, pageSize=page_size, totalPages=1, health=_disk_health(path))
    db = sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.15)
    try:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        where, values = [], []
        if source:
            where.append('source=?')
            values.append(source)
        if account:
            where.append('account=?')
            values.append(account)
        condition = (' WHERE ' + ' AND '.join(where)) if where else ''
        groups = [json.loads(r[0]) for r in db.execute('SELECT body FROM summaries'+condition+' LIMIT 1001', values)]
        if len(groups) > 1000:
            raise ValueError('请先选择批次或账户，避免读取全部诊断')
        total = db.execute('SELECT count(*) FROM attempts'+condition, values).fetchone()[0]
        pages = max(1, (total + page_size - 1)//page_size)
        page = min(page, pages)
        rows = db.execute('SELECT id,body FROM attempts'+condition+' ORDER BY at_us DESC LIMIT ? OFFSET ?',
                          [*values, page_size, (page-1)*page_size]).fetchall()
        items = []
        for key, body in rows:
            item = json.loads(body)
            opportunity = _read(db, 'opportunities', item['opportunityId']) or {}
            item['outcome'] = {name: opportunity.get(name) for name in ('winner', 'won', 'netPnl', 'unitPnl')}
            item['markouts'] = [json.loads(r[0]) for r in db.execute('SELECT body FROM points WHERE attempt=? ORDER BY horizon', (key,))]
            items.append(item)
        health = db.execute("SELECT body FROM meta WHERE key='health'").fetchone()
        health = json.loads(health[0]) if health else {}
        disk_health = _disk_health(path)
        if disk_health.get('updatedNs', 0) >= health.get('updatedNs', 0):
            health = disk_health or health
        return dict(schemaVersion=VERSION, status='ready', groups=groups, items=items, total=total,
                    page=page, pageSize=page_size, totalPages=pages, health=health)
    finally:
        db.close()


def _disk_health(path):
    health_file = path.parent/'health.json'
    try:
        if not path.parent.is_symlink() and not health_file.is_symlink() and health_file.is_file() and health_file.stat().st_size <= 8192:
            value = json.loads(health_file.read_text(encoding='utf-8'))
            return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        pass
    return {}
