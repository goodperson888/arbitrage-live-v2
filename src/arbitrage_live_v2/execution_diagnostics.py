"""Read committed events beside the trading transaction, never inside it."""
from collections import OrderedDict
from decimal import Decimal as D
import json
import sqlite3
import threading
import zlib

from arb_research.execution_telemetry import ExecutionTelemetry
from arb_research.execution_telemetry.contract import decimal, identity
from .pricing import fee_per_share


def decode(body):
    if isinstance(body, bytes) and body[:1] == b'Z':
        decoder = zlib.decompressobj()
        body = decoder.decompress(body[1:], 2_000_001)
        if len(body) > 2_000_000 or not decoder.eof:
            raise ValueError('诊断来源实体过大')
    return json.loads(body)


def shadow(order, evidence):
    """Use encoded shares, the exact cap and the available send-time depth."""
    result = dict(shadowStatus='unknown', shadowBasis='local_submission_snapshot_estimate')
    snap = evidence.get('submissionSnapshot') or {}
    now = evidence.get('submittedUs')
    book = snap.get('books', {}).get(order.get('side')) or {}
    rules = (order.get('execution') or {}).get('rules') or {}
    q, cap = decimal((order.get('execution') or {}).get('shares')), decimal(order.get('cap'))
    rate, exponent = decimal(rules.get('rate')), decimal(rules.get('exponent'))
    if (q is None or q <= 0 or cap is None or rate is None or exponent is None or not now
            or snap.get('timeSync', {}).get('status') != 'synced'):
        return result
    if any(not book.get(k) or not 0 <= now-book[k] <= 2_000_000 for k in ('sourceUs', 'receivedUs')):
        return result
    left, principal, fee = q, D(0), D(0)
    for raw_price, raw_size in sorted(book.get('asks', []), key=lambda x: D(x[0])):
        p, size = decimal(raw_price), decimal(raw_size)
        if p is None or size is None or not 0 < p <= 1 or size < 0:
            return result
        if p > cap:
            break
        take = min(left, size)
        principal += take*p
        fee += take*fee_per_share(p, rate, exponent)
        left -= take
        if not left:
            break
    if left:
        if book.get('coverage') == 'complete_asks':
            result['shadowStatus'] = 'insufficient_depth'
        return result
    result.update(shadowStatus='would_fill_snapshot', shadowQuantity=str(q),
                  shadowVwap=str(principal/q), shadowCost=str(principal+fee), shadowFee=str(fee))
    return result


class V2ExecutionDiagnostics:
    def __init__(self, store, *, start=True):
        self.store_path = store.path
        self.observer = ExecutionTelemetry(store.directory/'execution_diagnostics')
        self.stop = threading.Event()
        self.lock = threading.RLock()
        self.rows = OrderedDict()
        self.observer.flush()
        saved = self.observer.saved('v2Cursor')
        with sqlite3.connect(self.store_path.resolve().as_uri()+'?mode=ro', uri=True) as db:
            latest = db.execute('SELECT coalesce(max(seq),0) FROM events').fetchone()[0]
        self.cursor = latest if saved is None else int(saved)
        if saved is None:
            self.observer.checkpoint('v2Cursor', self.cursor)
            self.observer.flush()
        self.thread = None
        if start:
            self.thread = threading.Thread(target=self._run, name='v2-diagnostic-events', daemon=True)
            self.thread.start()

    def snapshot(self, snap, now):
        self.observer.snapshot(snap.get('market'), snap.get('diagnosticBooks', snap.get('books', {})),
                               snap.get('feed', {}), now, snap.get('labels'))

    def _existing(self, aid, event_id):
        with sqlite3.connect(self.observer.path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.2) as db:
            if db.execute('SELECT 1 FROM seen WHERE id=?', (event_id,)).fetchone():
                return None, True
            row = db.execute('SELECT body FROM attempts WHERE id=?', (aid,)).fetchone()
            return json.loads(row[0]) if row else {}, False

    def _event(self, db, seq, now, kind, body):
        allowed = {'ATTEMPT', 'ORDER_INTENT', 'ORDER_SUBMITTING', 'ORDER_ACK', 'ORDER_UNKNOWN',
                   'FILL_CONFIRMED', 'OFFICIAL_SETTLEMENT', 'RESIZE_REJECTED', 'NO_FILL',
                   'RISK_REJECTED', 'EXECUTION_RULE_REJECTED', 'SIGN_GATE_REJECTED',
                   'PREPARE_REJECTED', 'SEND_GATE_REJECTED', 'JOB_ERROR'}
        if kind not in allowed:
            return
        details = decode(body)
        order = details.get('order') or {}
        order_id = details.get('orderId') or order.get('id')
        if order_id and not order:
            row = db.execute("SELECT body FROM entities WHERE kind='orders' AND id=?", (order_id,)).fetchone()
            order = decode(row[0]) if row else {}
        evidence = details.get('comparisonEvidence') or order.get('comparisonEvidence') or {}
        decision = details.get('decisionId') or evidence.get('decisionId') or order.get('decisionId')
        if decision and kind in {'RISK_REJECTED', 'EXECUTION_RULE_REJECTED'}:
            aid, eid = identity('v2', decision, 1), f'v2-event:{seq}'
            previous, seen = self._existing(aid, eid)
            previous = self.rows.get(aid, previous or {})
            if previous and not seen:
                row = dict(previous, eventId=eid, kind='abandoned', checkRejected=True, atUs=now,
                           reason=details.get('reason') or '；'.join(details.get('reasons', [])))
                if not self.observer.record(row):
                    raise RuntimeError('诊断拒绝事件未入队')
                self.rows[aid] = row
            return
        if not decision or not evidence.get('market'):
            return  # Old records do not gain invented identities.
        aid, eid = identity('v2', decision, order.get('attempt', 1)), f'v2-event:{seq}'
        previous, seen = self._existing(aid, eid)
        if seen:
            return
        previous = self.rows.get(aid, previous or {})
        market = evidence['market']
        stage = {'ATTEMPT': 'attempt', 'ORDER_INTENT': 'attempt', 'ORDER_SUBMITTING': 'encoded',
                 'ORDER_UNKNOWN': 'unknown', 'RESIZE_REJECTED': 'checked_rejected', 'NO_FILL': 'checked_rejected',
                 'FILL_CONFIRMED': 'filled', 'OFFICIAL_SETTLEMENT': 'opportunity'}.get(kind, 'attempt')
        if kind == 'ORDER_ACK':
            status = details.get('status')
            stage = ('no_fill' if status == 'REJECTED' and details.get('rejectionCode') == 'fok_not_filled'
                     else 'venue_rejected' if status == 'REJECTED' else 'unknown' if status == 'UNKNOWN' else 'encoded')
        local_rejected = kind in {'SIGN_GATE_REJECTED', 'PREPARE_REJECTED', 'SEND_GATE_REJECTED'}
        if local_rejected:
            stage = 'abandoned'
        if kind == 'JOB_ERROR':
            stage = 'unknown' if order.get('status') in {'UNKNOWN', 'SUBMITTING'} else 'abandoned'
        book = (evidence.get('decisionSnapshot') or {}).get('books', {}).get(evidence['side'], {})
        row = dict(previous, eventId=eid, attemptId=aid, kind=stage, source='v2',
            accountId=evidence['instanceId'], strategyId=evidence['strategyId'],
            definitionHash=evidence.get('definitionHash'), mode=evidence['mode'],
            marketId=market['marketId'], endUs=market['endUs'], side=evidence['side'],
            firstUs=previous.get('firstUs', evidence['decisionUs']), decisionUs=evidence['decisionUs'],
            atUs=now, orderId=order_id, sizing=evidence.get('sizing'), step=evidence.get('step'),
            cap=evidence.get('cap'), budget=evidence.get('budget'),
            reason=details.get('reason') or '；'.join(details.get('reasons', [])), checkRejected=local_rejected,
            referenceAsk=book.get('asks', [[None]])[0][0] if book.get('asks') else None,
            referenceMid=previous.get('referenceMid', book.get('referenceMid')),
            clockSynced=(evidence.get('decisionSnapshot') or {}).get('timeSync', {}).get('status') == 'synced',
            clockGeneration=(evidence.get('decisionSnapshot') or {}).get('timeSync', {}).get('generation'),
            submittedUs=None if kind == 'ORDER_INTENT' else evidence.get('submittedUs'),
            acknowledgedUs=None if kind == 'ORDER_INTENT' else evidence.get('acknowledgedUs'))
        if kind in {'ORDER_SUBMITTING', 'ORDER_ACK'}:
            row.update(shadow(order, evidence))
        if kind == 'FILL_CONFIRMED':
            fill = details['fill']
            q = (decimal(previous.get('quantity')) or D(0)) + D(fill['quantity'])
            fee = (decimal(previous.get('fee')) or D(0)) + D(fill['fee'])
            cost = (decimal(previous.get('cost')) or D(0)) + D(fill['principal']) + D(fill['fee'])
            row.update(quantity=str(q), cost=str(cost), fee=str(fee), vwap=str((cost-fee)/q),
                       confirmedUs=details.get('confirmedObservedUs', now),
                       exchangeExecutionUs=None, anchorUs=previous.get('anchorUs') or details.get('confirmedObservedUs', now),
                       timeBasis='confirmation_observed')
            if not previous.get('anchorUs'):
                row['referenceMid'] = None  # The old decision midpoint is not the fill midpoint.
        if not self.observer.record(row):
            raise RuntimeError('执行诊断队列未接收事件，停止本次诊断游标推进')
        self.rows[aid] = row
        self.rows.move_to_end(aid)
        if len(self.rows) > 1024:
            self.rows.popitem(last=False)
        if kind == 'OFFICIAL_SETTLEMENT':
            self.observer.snapshot(None, {}, {}, now, {market['marketId']: dict(winner=details['winner'])})

    def poll(self):
        with self.lock, sqlite3.connect(self.store_path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.15) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            rows = db.execute('SELECT seq,at_us,kind,body FROM events WHERE seq>? ORDER BY seq LIMIT 128', (self.cursor,)).fetchall()
            for record in rows:
                self._event(db, *record)
                self.cursor = record[0]
            if rows:
                if not self.observer.checkpoint('v2Cursor', self.cursor):
                    raise RuntimeError('诊断游标写入失败')
                if not self.observer.flush():
                    raise RuntimeError('诊断写入未完成')
            return len(rows)

    def _run(self):
        while not self.stop.wait(.5):
            try:
                self.poll()
            except Exception as exc:
                self.observer.health.update(errors=self.observer.health['errors']+1,
                    error=f'诊断事件读取：{type(exc).__name__}')
                self.observer._health_file()
                break

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(timeout=5)
        try:
            for _ in range(4):
                if self.poll() < 128:
                    break
        except Exception:
            self.observer.health['errors'] += 1
        self.observer.close()
