"""Local order history. Read one WAL snapshot without taking the trading writer's lock."""
from contextlib import closing
from decimal import Decimal, localcontext
import json
import sqlite3

from .common import Rejected
from .store import OPEN_ORDERS, Store

TIMES = {'created': 'createdUs', 'opened': 'openedUs', 'resolved': 'resolvedUs'}
ORDER_FIELDS = ('id', 'instanceId', 'manualTest', 'attempt', 'localRecheckUsed', 'side', 'createdUs', 'status', 'budget',
                'reserve', 'confirmedCost', 'confirmedQuantity', 'cap', 'remoteId', 'reason', 'feeReviewed',
                'reconciliation', 'sendLiquidity', 'rejectionCode', 'rejectionDepth', 'receipt', 'integrityIssue',
                'reviewConflict', 'cycleId', 'rejectStage', 'executionTiming', 'localDepth', 'metadataReview')
POSITION_FIELDS = ('id', 'orderId', 'status', 'quantity', 'cost', 'fee', 'won', 'pnl', 'payout',
                   'resolvedUs', 'collateralStatus')


def _pick(data, fields):
    return {key: data[key] for key in fields if key in data}


def _first_confirmations(db):
    result = {}
    for at, body in db.execute("SELECT at_us,body FROM events WHERE kind='FILL_CONFIRMED' ORDER BY seq"):
        event = json.loads(body)
        result.setdefault(event.get('orderId'), event.get('confirmedObservedUs') or at)
    return result


LOCAL = ('SIGN_GATE_REJECTED', 'PREPARE_REJECTED', 'SEND_GATE_REJECTED')


def _legacy_blocks(db):
    return {json.loads(body).get('orderId'): kind for kind, body in db.execute(
        'SELECT kind,body FROM events WHERE kind IN (?,?,?)', LOCAL)}


def _execution_stats(rows):
    # SUBMITTING is persisted before I/O. It is not proof of receipt or a zero fill.
    result = dict(local=0, venue=0, venueZero=0, filled=0, uncertain=0,
                  stages=dict.fromkeys(LOCAL, 0), fokZero=0)
    for r in rows:
        if 'position' in r:
            result['filled'] += 1
        elif r.get('rejectStage') in LOCAL and _matches(r, 'zero'):
            result['local'] += 1
            result['stages'][r['rejectStage']] += 1
            continue
        elif (r['status'] in ('UNKNOWN', 'SUBMITTING') or r.get('reviewedLocally')
              or not (r.get('remoteId') or r.get('rejectionCode'))):
            result['uncertain'] += 1
            continue
        elif _matches(r, 'zero'):
            result['venueZero'] += 1
            result['fokZero'] += int(r.get('rejectionCode') == 'fok_not_filled')
        result['venue'] += 1
    return result


def _records(db):
    legacy = None
    first = None
    rows = db.execute("""SELECT o.body,p.body FROM entities o LEFT JOIN entities p
                         ON p.kind='positions' AND p.id=o.id
                         WHERE o.kind='orders' ORDER BY o.rowid DESC""")
    for raw, position in rows:
        order = Store._decode(raw)
        pos = Store._decode(position) if position else {}
        row = _pick(order, ORDER_FIELDS)
        if order['status'] == 'REJECTED' and not (order.get('rejectStage') or order.get('rejectionCode') or pos):
            if legacy is None:
                legacy = _legacy_blocks(db)
            if order['id'] in legacy:
                row['rejectStage'] = legacy[order['id']]
        if str(row.get('rejectionCode', '')).endswith('_reviewed'):
            row['reviewedLocally'] = True
        row['market'] = _pick(order.get('market', {}), ('slug', 'startUs', 'endUs'))
        row['execution'] = _pick(order.get('execution') or {}, ('principal',))
        if pos:
            evidence = order.get('comparisonEvidence') or {}
            opened = pos.get('openedUs') or evidence.get('firstConfirmedObservedUs') or evidence.get('confirmedUs')
            if not opened:
                if first is None:
                    first = _first_confirmations(db)
                opened = first.get(order['id'])
            row['openedUs'] = opened
            row['resolvedUs'] = pos.get('resolvedUs')
            row['position'] = _pick(pos, POSITION_FIELDS)
        yield row


def _matches(row, status):
    pos = row.get('position', {})
    return {'all': True, 'pending': row['status'] in OPEN_ORDERS,
            'open': pos.get('status') == 'OPEN', 'resolved': pos.get('status') == 'RESOLVED',
            'zero': row['status'] in ('REJECTED', 'CANCELED') and not pos and not Decimal(row['confirmedQuantity']),
            'filled': bool(pos)}[status]


def query(path, params):
    if set(params) - {'startUs', 'endUs', 'basis', 'source', 'status', 'page', 'size'}:
        raise Rejected('未知订单查询条件')
    basis = params.get('basis', 'created')
    source = params.get('source', 'all')
    status = params.get('status', 'all')
    if (basis not in TIMES or source not in ('all', 'strategy', 'manual')
            or status not in ('all', 'open', 'resolved', 'zero', 'pending', 'filled')):
        raise Rejected('订单时间、来源或状态无效')
    try:
        page, size = int(params.get('page', 1)), int(params.get('size', 20))
        start, end = int(params.get('startUs', 0)), int(params.get('endUs', 2**63-1))
    except (TypeError, ValueError):
        raise Rejected('请输入有效的订单页码和时间') from None
    if not 0 <= start < end <= 2**63-1 or page < 1 or size not in (10, 20, 50, 100):
        raise Rejected('请检查页码、每页条数与起止时间')
    rows = []
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        for row in _records(db):
            if source != 'all' and bool(row.get('manualTest')) != (source == 'manual'):
                continue
            at = row.get(TIMES[basis])
            if at is not None and start <= at < end and _matches(row, status):
                rows.append(row)
    rows.sort(key=lambda r: r[TIMES[basis]], reverse=True)
    pages = max(1, (len(rows) + size - 1) // size)
    page = min(page, pages)
    positions = [r['position'] for r in rows if 'position' in r]
    settled = [p for p in positions if p['status'] == 'RESOLVED']
    with localcontext() as ctx:
        ctx.prec = 60
        stats = dict(orders=len(rows), filled=len(positions), resolved=len(settled),
                     wins=sum(p['won'] is True for p in settled), open=len(positions)-len(settled),
                     pending=sum(_matches(r, 'pending') for r in rows), zero=sum(_matches(r, 'zero') for r in rows),
                     cost=str(sum(Decimal(p['cost']) for p in positions)),
                     fee=str(sum(Decimal(p['fee']) for p in positions)),
                     pnl=str(sum(Decimal(p['pnl']) for p in settled)))
    return dict(items=rows[(page-1)*size:page*size], page=page, pages=pages, size=size, stats=stats,
                executionStats=_execution_stats(rows))
